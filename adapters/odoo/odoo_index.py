"""Odoo index: the links Graphify does not follow (_inherit, method overrides, views, module dependencies).

Reads source files only. Never imports or runs Odoo code, needs no database and no extra packages.

Build:
  python odoo_index.py build --release-dir <graphs/release> --core <src/core> --addons <src/addons>
  python odoo_index.py installed --release-dir <graphs/release> --file <applist.xlsx|csv> --date YYYY-MM-DD

Look up (all accept --release-dir, --limit N, --json):
  model sale.order               who defines and extends a model
  method sale.order action_confirm   every definition and override
  field sale.order partner_id    every definition and change of a field
  view sale.view_order_form      a view and everything built on it
  views sale.order               base views of a model
  module tomo_einvoice           dependencies, dependents, models and views touched
  find einvoice                  search model names, view ids and module names
  stats                          totals, and anything that could not be read

Read code from GitHub at the released version (needs git; packages only, never writes to GitHub):
  code sale.order action_confirm [--module NAME] [--latest]    just that method
  file sale/views/sale_order_views.xml --lines 185-230         part of a file
"""
import argparse
import ast
import collections
import csv
import json
import os
import re
import subprocess
import sys
import time
import warnings
import zipfile
import xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from xml.parsers import expat

SKIP_DIRS = {"tests", "i18n", "node_modules", "__pycache__", ".git", "lib"}
OTHER_REGISTRIES = {"Component": "component", "AbstractComponent": "component",
                    "Datamodel": "datamodel"}


# ---------------------------------------------------------------- reading python
def literal(node, consts):
    """Value of a literal, or of a module-level string constant. Raises ValueError otherwise."""
    if isinstance(node, ast.Name) and node.id in consts:
        return consts[node.id]
    if isinstance(node, (ast.List, ast.Tuple)):
        return [literal(e, consts) for e in node.elts]
    return ast.literal_eval(node)


def read_class(cls, rel, consts, problems):
    attrs, fields, methods = {}, {}, {}
    consts = dict(consts)  # class-level strings count too, e.g. _inherit = [_name, "some.mixin"]
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            consts.update({t.id: stmt.value.value for t in stmt.targets if isinstance(t, ast.Name)})
        if isinstance(stmt, ast.Assign):
            pairs = [(t.id, stmt.value) for t in stmt.targets if isinstance(t, ast.Name)]
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            pairs = [(stmt.target.id, stmt.value)]
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            calls_super = any(isinstance(n, ast.Name) and n.id == "super" for n in ast.walk(stmt))
            methods[stmt.name] = [stmt.lineno, calls_super]
            continue
        else:
            continue
        for name, value in pairs:
            if name in ("_name", "_inherit", "_inherits"):
                try:
                    attrs[name] = literal(value, consts)
                except (ValueError, TypeError, SyntaxError):
                    problems.append([rel, stmt.lineno, "%s.%s is not a plain value" % (cls.name, name)])
            elif (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                  and isinstance(value.func.value, ast.Name) and value.func.value.id == "fields"):
                target = None
                if value.args and isinstance(value.args[0], ast.Constant) and isinstance(value.args[0].value, str):
                    target = value.args[0].value
                for kw in value.keywords:
                    if kw.arg == "comodel_name" and isinstance(kw.value, ast.Constant):
                        target = kw.value.value
                relational = value.func.attr in ("Many2one", "One2many", "Many2many")
                fields[name] = [stmt.lineno, value.func.attr, target if relational else None]
    if "_name" not in attrs and "_inherit" not in attrs:
        return None
    parents = attrs.get("_inherit") or []
    parents = [parents] if isinstance(parents, str) else [p for p in parents if isinstance(p, str)]
    # Same rule as Odoo 16: without _name, a single parent means "extend it".
    name = attrs.get("_name") or (parents[0] if len(parents) == 1 else cls.name)
    bases = [b.attr if isinstance(b, ast.Attribute) else getattr(b, "id", "") for b in cls.bases]
    registry = next((OTHER_REGISTRIES[b] for b in bases if b in OTHER_REGISTRIES), "model")
    delegated = attrs.get("_inherits")
    return {"cls": cls.name, "line": cls.lineno, "file": rel, "model": name,
            "extends": name in parents, "parents": [p for p in parents if p != name],
            "delegates": sorted(delegated) if isinstance(delegated, dict) else [],
            "registry": registry, "fields": fields, "methods": methods}


def imported_files(root, module, trees):
    """Python files reached from the module's __init__.py, i.e. the ones Odoo really loads."""
    seen, todo = set(), [module + "/__init__.py"]
    prefix = "odoo.addons." + module

    def push(parts):
        base = "/".join(parts)
        for cand in (base + ".py", base + "/__init__.py"):
            if cand in trees:
                todo.append(cand)

    while todo:
        rel = todo.pop()
        if rel in seen or rel not in trees:
            continue
        seen.add(rel)
        package = rel.split("/")[:-1]
        for node in ast.walk(trees[rel]):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    start = package[:len(package) - node.level + 1]
                elif node.module and (node.module + ".").startswith(prefix + "."):
                    start = [module]
                else:
                    continue
                tail = node.module or ""
                if not node.level:
                    tail = tail[len(prefix):].lstrip(".")
                target = start + [p for p in tail.split(".") if p]
                for depth in range(len(start) + 1, len(target) + 1):
                    push(target[:depth])
                for alias in node.names:
                    push(target + [alias.name])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if (alias.name + ".").startswith(prefix + "."):
                        push([module] + [p for p in alias.name[len(prefix):].split(".") if p])
    return seen


# ------------------------------------------------------------------- reading xml
def read_xml(path, rel, module, problems):
    """View records, QWeb templates and web client templates. Keeps what was read before any XML error."""
    out, stack = [], []
    current = {"view": None, "field": None}

    def full(xmlid):
        return xmlid if not xmlid or "." in xmlid else "%s.%s" % (module, xmlid)

    def start(tag, a):
        stack.append(tag)
        line = parser.CurrentLineNumber
        if tag == "record" and a.get("model") == "ir.ui.view":
            current["view"] = {"id": full(a.get("id")), "kind": "view", "line": line, "file": rel,
                               "model": "", "inherit": None, "depth": len(stack)}
        elif tag == "field" and current["view"] and len(stack) == current["view"]["depth"] + 1:
            current["field"] = a.get("name")
            if a.get("name") == "inherit_id":
                ref = a.get("ref")
                if not ref:
                    m = re.search(r"ref\(\s*['\"]([\w.]+)['\"]", a.get("eval") or "")
                    ref = m.group(1) if m else None
                if ref:
                    current["view"]["inherit"] = full(ref)
                elif (a.get("eval") or "").strip() not in ("False", ""):
                    problems.append([rel, line, "inherit_id is not a plain reference"])
        elif tag == "template" and a.get("id"):
            out.append({"id": full(a["id"]), "kind": "qweb", "line": line, "file": rel,
                        "model": "", "inherit": full(a.get("inherit_id"))})
        elif a.get("t-inherit"):
            out.append({"id": a.get("t-name") or "(unnamed, line %d)" % line, "kind": "web-client",
                        "line": line, "file": rel, "model": "", "inherit": a["t-inherit"]})
        elif a.get("t-name") and "/static/" in rel:
            out.append({"id": a["t-name"], "kind": "web-client", "line": line, "file": rel,
                        "model": "", "inherit": None})

    def text(data):
        view = current["view"]
        if view and current["field"] == "model" and len(stack) == view["depth"] + 1:
            view["model"] += data.strip()

    def end(tag):
        view = current["view"]
        if view and tag == "field" and len(stack) == view["depth"] + 1:
            current["field"] = None
        if view and tag == "record" and len(stack) == view["depth"]:
            view.pop("depth")
            out.append(view)
            current["view"] = None
        stack.pop()

    parser = expat.ParserCreate()
    parser.StartElementHandler, parser.EndElementHandler, parser.CharacterDataHandler = start, end, text
    try:
        with open(path, "rb") as fh:
            parser.ParseFile(fh)
    except expat.ExpatError as exc:
        problems.append([rel, exc.lineno, "invalid XML: %s" % exc])
    return out


# ------------------------------------------------------------------------- build
def read_module(job):
    origin, root, module = job
    warnings.filterwarnings("ignore")
    problems, trees, classes, views = [], {}, [], []
    base = os.path.join(root, module)
    manifest = {}
    try:
        with open(os.path.join(base, "__manifest__.py"), encoding="utf-8-sig") as fh:
            manifest = ast.literal_eval(fh.read())
    except (OSError, ValueError, SyntaxError) as exc:
        problems.append([module + "/__manifest__.py", 0, "manifest not readable: %s" % exc])
    xml_files = []
    for folder, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, root).replace("\\", "/")
            if name.endswith(".py") and name != "__manifest__.py":
                try:
                    with open(path, encoding="utf-8-sig") as fh:
                        trees[rel] = ast.parse(fh.read())
                except (SyntaxError, ValueError, OSError) as exc:
                    problems.append([rel, getattr(exc, "lineno", 0) or 0, "python not readable: %s" % exc])
            elif name.endswith(".xml"):
                xml_files.append((path, rel))
    loaded = imported_files(root, module, trees)
    for rel, tree in trees.items():
        consts = {t.id: s.value.value for s in tree.body if isinstance(s, ast.Assign)
                  and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str)
                  for t in s.targets if isinstance(t, ast.Name)}
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                item = read_class(node, rel, consts, problems)
                if item:
                    item.update(module=module, origin=origin, loaded=rel in loaded)
                    classes.append(item)
    listed = {"%s/%s" % (module, str(p).lstrip("./")) for key in ("data", "demo", "init_xml", "update_xml")
              for p in manifest.get(key) or []}
    for path, rel in xml_files:
        for view in read_xml(path, rel, module, problems):
            view.update(module=module, origin=origin,
                        loaded=view["kind"] == "web-client" or rel in listed)
            views.append(view)
    info = {"origin": origin, "depends": manifest.get("depends") or [],
            "version": str(manifest.get("version", "")), "name": str(manifest.get("name", "")),
            "installable": manifest.get("installable", True), "auto_install": bool(manifest.get("auto_install"))}
    return module, info, classes, views, [[origin] + p for p in problems]


def link_short_names(views):
    """Web client templates may be named "ProductScreen" but inherited as "point_of_sale.ProductScreen"."""
    web = [v for v in views if v["kind"] == "web-client"]
    ids = {v["id"] for v in web}
    short = collections.defaultdict(set)
    for v in web:
        if "." not in v["id"] and not v["id"].startswith("("):
            short[v["id"]].add(v["module"])
    for v in web:
        if v["id"] in short:
            v["id"] = "%s.%s" % (v["module"], v["id"])
        parent = v["inherit"]
        if parent and parent not in ids and "." not in parent:
            continue
        if parent in short and len(short[parent]) == 1:
            v["inherit"] = "%s.%s" % (next(iter(short[parent])), parent)


def build(args):
    started = time.time()
    jobs = []
    for origin, root in (("core", os.path.join(args.core, "odoo", "addons")), ("addon", args.addons)):
        jobs += [(origin, root, m) for m in sorted(os.listdir(root))
                 if os.path.exists(os.path.join(root, m, "__manifest__.py"))]
    index = {"modules": {}, "classes": [], "views": [], "problems": []}
    with ProcessPoolExecutor(args.workers) as pool:
        for module, info, classes, views, problems in pool.map(read_module, jobs, chunksize=16):
            if module in index["modules"]:
                problems.append([info["origin"], module, 0, "module exists in both core and add-ons"])
            index["modules"][module] = info
            index["classes"] += classes
            index["views"] += views
            index["problems"] += problems
    link_short_names(index["views"])
    index["meta"] = {"release": os.path.basename(os.path.abspath(args.release_dir)),
                     "built": time.strftime("%Y-%m-%d %H:%M"), "core": args.core, "addons": args.addons}
    os.makedirs(args.release_dir, exist_ok=True)
    target = os.path.join(args.release_dir, "odoo-index.json")
    with open(target + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(index, fh, separators=(",", ":"))
    os.replace(target + ".tmp", target)
    print("Built %s in %.0fs: %d modules, %d classes, %d views, %d problems" % (
        target, time.time() - started, len(index["modules"]), len(index["classes"]),
        len(index["views"]), len(index["problems"])))


# ---------------------------------------------------------------- installed list
def table_rows(path):
    if not path.lower().endswith(".xlsx"):
        with open(path, encoding="utf-8-sig", newline="") as fh:
            return [[c.strip() for c in row] for row in csv.reader(fh)]
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            shared = ["".join(t.text or "" for t in si.iter(ns + "t"))
                      for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(ns + "si")]
        sheet = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))[0]
        rows = []
        for row in ET.fromstring(z.read(sheet)).iter(ns + "row"):
            cells = {}
            for c in row.findall(ns + "c"):
                col = 0
                for ch in re.sub(r"\d", "", c.get("r")):
                    col = col * 26 + ord(ch) - 64
                v = c.find(ns + "v")
                if c.get("t") == "s" and v is not None:
                    value = shared[int(v.text)]
                elif c.get("t") == "inlineStr":
                    value = "".join(t.text or "" for t in c.iter(ns + "t"))
                else:
                    value = v.text if v is not None else ""
                cells[col] = (value or "").strip()
            rows.append([cells.get(i, "") for i in range(1, max(cells, default=0) + 1)])
        return rows


def installed(args):
    index = load(args)[0]
    rows = table_rows(args.file)
    header = [h.lower() for h in rows[0]]
    name_col = next((i for i, h in enumerate(header) if h in ("technical name", "name")
                     and ("technical name" not in header or h == "technical name")), None)
    state_col = next((i for i, h in enumerate(header) if h in ("status", "state")), None)
    if name_col is None:
        sys.exit("No 'Technical Name' (or 'name') column found. Columns: %s" % rows[0])
    names = {r[name_col] for r in rows[1:] if len(r) > name_col and r[name_col] and
             (state_col is None or (len(r) > state_col and r[state_col].lower() == "installed"))}
    unknown = sorted(names - set(index["modules"]))
    target = os.path.join(args.release_dir, "installed.json")
    with open(target, "w", encoding="utf-8") as fh:
        json.dump({"date": args.date, "source": os.path.basename(args.file), "modules": sorted(names)}, fh, indent=1)
    print("Saved %s: %d installed modules as of %s" % (target, len(names), args.date))
    print("Installed but not in this release: %s" % (", ".join(unknown) or "none"))


# ----------------------------------------------------------------------- lookups
def load(args):
    args.release_dir = args.release_dir or os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(args.release_dir, "odoo-index.json")
    if not os.path.exists(path):
        sys.exit("No index at %s. Run 'build' first." % path)
    with open(path, encoding="utf-8") as fh:
        index = json.load(fh)
    listing = None
    path = os.path.join(args.release_dir, "installed.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            listing = json.load(fh)
        listing["set"] = set(listing["modules"])
    set_layout(index)
    return index, listing


class Printer:
    def __init__(self, args, index, listing):
        self.args, self.listing, self.data = args, listing, {}
        if not args.json:
            when = "installed list as of %s" % listing["date"] if listing else "no installed list"
            print("[%s | %s]" % (index["meta"]["release"], when))

    def on(self, module):
        return bool(self.listing) and module in self.listing["set"]

    def text(self, line):
        if not self.args.json:
            print(line)

    def group(self, title, items, fmt):
        """Installed modules first. Every item is counted, and a cut list always says so."""
        items = sorted(items, key=lambda i: (not i.get("loaded", True), i["origin"] != "core", i["module"], i["line"]))
        if self.args.json:
            keep = ("module", "line", "model", "id", "inherit", "extends", "parents", "loaded")
            self.data[title] = [dict({k: i[k] for k in keep if k in i}, installed=self.on(i["module"]),
                                     **({"path": where(i)} if i.get("file") else {})) for i in items]
            return
        if not self.listing:
            parts = [("", items)]
        else:
            parts = [(" - installed", [i for i in items if self.on(i["module"])]),
                     (" - not in the installed list", [i for i in items if not self.on(i["module"])])]
        for suffix, part in parts:
            print("\n%s%s: %d" % (title, suffix, len(part)))
            for i in part[:self.args.limit]:
                print("  %-44s %s%s" % (i["module"], fmt(i), "" if i.get("loaded", True) else "  [file not loaded by the module]"))
            if len(part) > self.args.limit:
                print("  ... %d more (use --limit %d)" % (len(part) - self.args.limit, len(part)))

    def done(self):
        if self.args.json:
            print(json.dumps(self.data, indent=1))


MODULES = {}  # filled for a hand-over package, where files live in different places


def set_layout(index):
    MODULES.clear()
    if index["meta"].get("layout") == "package":
        MODULES.update(index["modules"])


def where(item, line=None):
    """Path and line of an item, as it can be opened from where the index is used."""
    spot = "%s:%s" % (item["file"], line or item["line"])
    info = MODULES.get(item["module"])
    if not info:
        return "%s/%s" % ("core/odoo/addons" if item["origin"] == "core" else "addons", spot)
    return "%s [%s]" % (spot, info["repo"])


def classes_of(index, model):
    found = [c for c in index["classes"] if c["model"] == model]
    if not found:
        near = sorted({c["model"] for c in index["classes"] if model.lower() in c["model"].lower()})[:15]
        print("No model named '%s'.%s" % (model, " Close matches: " + ", ".join(near) if near else ""))
        sys.exit(4)
    return found


def ancestors(index, model):
    """Models this one takes behaviour from (mixins), at any depth."""
    parents = collections.defaultdict(set)
    for c in index["classes"]:
        parents[c["model"]].update(c["parents"])
    seen, todo = set(), [model]
    while todo:
        for p in parents[todo.pop()]:
            if p not in seen and p != model:
                seen.add(p)
                todo.append(p)
    return seen


def cmd_model(args, index, listing):
    found = classes_of(index, args.model)
    p = Printer(args, index, listing)
    fmt = lambda c: "%s  (%d fields, %d methods%s)" % (where(c), len(c["fields"]), len(c["methods"]),
                                                       "; also inherits " + ", ".join(c["parents"]) if c["parents"] else "")
    p.group("Defined in", [c for c in found if not c["extends"]], fmt)
    p.group("Extended by", [c for c in found if c["extends"]], fmt)
    p.group("Used as a parent by other models", [c for c in index["classes"] if args.model in c["parents"]],
            lambda c: "%s -> %s" % (where(c), c["model"]))
    p.done()


def member(args, index, listing, kind, name, fmt):
    found = classes_of(index, args.model)
    p = Printer(args, index, listing)
    pick = lambda cs: [dict(c, line=c[kind][name][0], detail=c[kind][name]) for c in cs if name in c[kind]]
    own = pick(found)
    mixins = ancestors(index, args.model)
    inherited = pick([c for c in index["classes"] if c["model"] in mixins])
    if not own and not inherited:
        names = sorted({n for c in found for n in c[kind] if name.lower() in n.lower()})[:15]
        print("'%s' has no %s '%s' in the code.%s" % (args.model, kind[:-1], name, " Close matches: " + ", ".join(names) if names else ""))
        sys.exit(4)
    p.group("On %s" % args.model, own, fmt)
    if inherited:
        p.group("On parent models (mixins)", inherited, lambda c: "%s  [%s]" % (fmt(c), c["model"]))
    p.done()


def cmd_method(args, index, listing):
    member(args, index, listing, "methods", args.name,
           lambda c: "%s  %s" % (where(c), "calls super" if c["detail"][1] else "NO super call"))


def cmd_field(args, index, listing):
    member(args, index, listing, "fields", args.name,
           lambda c: "%s  %s%s" % (where(c), c["detail"][1], " -> " + c["detail"][2] if c["detail"][2] else ""))


def cmd_view(args, index, listing):
    base = [v for v in index["views"] if v["id"] == args.id]
    children = collections.defaultdict(list)
    for v in index["views"]:
        if v["inherit"]:
            children[v["inherit"]].append(v)
    if not base and args.id not in children:
        near = sorted({v["id"] for v in index["views"] if args.id.split(".")[-1].lower() in v["id"].lower()})[:15]
        print("No view '%s'.%s" % (args.id, " Close matches: " + ", ".join(near) if near else ""))
        sys.exit(4)
    p = Printer(args, index, listing)
    p.group("Defined in", base, lambda v: "%s  %s%s" % (where(v), v["model"] or v["kind"], "  builds on " + v["inherit"] if v["inherit"] else ""))
    below, seen, todo = [], {args.id}, [(args.id, 1)]
    while todo:
        parent, depth = todo.pop(0)
        for v in children[parent]:
            below.append(dict(v, depth=depth))
            if v["id"] not in seen:
                seen.add(v["id"])
                todo.append((v["id"], depth + 1))
    p.group("Changed by", below, lambda v: "%s  %s%s" % (where(v), v["id"], "  (via %s)" % v["inherit"] if v["depth"] > 1 else ""))
    p.done()


def cmd_views(args, index, listing):
    classes_of(index, args.model)
    count = collections.Counter(v["inherit"] for v in index["views"] if v["inherit"])
    p = Printer(args, index, listing)
    p.group("Base views of %s" % args.model, [v for v in index["views"] if v["model"] == args.model and not v["inherit"]],
            lambda v: "%s  %s  (changed directly by %d)" % (where(v), v["id"], count[v["id"]]))
    p.done()


def cmd_module(args, index, listing):
    info = index["modules"].get(args.name)
    if not info:
        near = [m for m in sorted(index["modules"]) if args.name.lower() in m.lower()][:15]
        print("No module '%s'.%s" % (args.name, " Close matches: " + ", ".join(near) if near else ""))
        sys.exit(4)
    p = Printer(args, index, listing)
    users = [{"module": m, "origin": i["origin"], "line": 0} for m, i in index["modules"].items() if args.name in i["depends"]]
    p.data["module"] = dict(info, installed=p.on(args.name))
    p.text("%s  version %s  %s" % (args.name, info["version"], "" if not listing else "installed" if p.on(args.name) else "not in the installed list"))
    p.text("Depends on: %s" % (", ".join(info["depends"]) or "nothing"))
    p.group("Modules that depend on it", users, lambda u: "")
    p.group("Models it defines or extends", [c for c in index["classes"] if c["module"] == args.name],
            lambda c: "%s %s  %s" % ("extends" if c["extends"] else "defines", c["model"], where(c)))
    p.group("Views it changes", [v for v in index["views"] if v["module"] == args.name and v["inherit"]],
            lambda v: "%s  %s" % (v["inherit"], where(v)))
    p.done()


# ------------------------------------------------------- code from GitHub, read only
def git_env():
    """Fail with a message instead of waiting for someone to type a password or accept a host key."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    if not (env.get("GIT_SSH_COMMAND") or env.get("GIT_SSH")
            or subprocess.run(["git", "config", "--get", "core.sshCommand"], capture_output=True).stdout.strip()):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o ConnectTimeout=15"
    return env


ENV = {}


def git(cwd, *args, check=True, data=None, extra=None):
    ENV.update(ENV or git_env())
    feed = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    run = subprocess.run(["git", "-C", cwd] + list(args), capture_output=True, env=dict(ENV, **(extra or {})), **feed)
    if check and run.returncode:
        raise RuntimeError(run.stderr.decode("utf-8", "replace").strip()[-400:] or "git %s failed" % args[0])
    return run


def source_of(index, module):
    info = index["modules"].get(module)
    if not info:
        sys.exit("No module '%s' in this release." % module)
    if not info.get("commit"):
        sys.exit("No GitHub source is recorded for '%s'." % module)
    return info


def home(name):
    """The map's own folder inside Claude's folder, which is the one that is kept when Claude runs in a container."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(base, "odoo-map", name)


def addresses(info):
    """Where a repository can be read. A deploy key works over SSH and a token over HTTPS, so both are tried."""
    fixed = os.environ.get("ODOO_MAP_URL_" + re.sub(r"\W", "_", info["repo"]).upper())
    if fixed:
        return [fixed]
    ssh = re.match(r"git@github\.com:(.+)$", info["url"])
    return [info["url"]] + (["https://github.com/" + ssh.group(1)] if ssh else [])


def key_env(url):
    """Use the key made by setup_odoo_map.py for the private repository only, and trust only GitHub's published host key."""
    key = os.environ.get("ODOO_MAP_SSH_KEY") or home("odoo_map_key")
    hosts = os.path.join(os.path.dirname(os.path.abspath(__file__)), "github_known_hosts")
    if not url.startswith("git@github.com:") or not os.path.isfile(key) or not os.path.isfile(hosts):
        return {}
    return {"GIT_SSH_COMMAND": "ssh -i '%s' -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=yes "
                               "-o 'UserKnownHostsFile=\"%s\"'" % (key.replace("\\", "/"), hosts.replace("\\", "/"))}


def online(path, info, *args, data=None):
    """Run a Git command that may download. If one address is refused, try the next and remember which one worked."""
    now = git(path, "remote", "get-url", "origin").stdout.decode().strip()
    errors = []
    for url in sorted(addresses(info), key=lambda u: u != now):
        git(path, "remote", "set-url", "origin", url)
        try:
            return git(path, *args, data=data, extra=key_env(url))
        except RuntimeError as exc:
            errors.append("%s: %s" % (url, exc))
    raise RuntimeError("\n".join(errors))


def open_cache(info):
    """Local cache of one repository. Files are downloaded only when they are read."""
    cache = os.environ.get("ODOO_MAP_CACHE") or home("cache")
    path = os.path.join(cache, info["repo"])
    if not os.path.isdir(os.path.join(path, ".git")):
        os.makedirs(path, exist_ok=True)
        git(path, "init", "-q")
        git(path, "remote", "add", "origin", addresses(info)[0])
        git(path, "config", "remote.origin.promisor", "true")
        git(path, "config", "remote.origin.partialclonefilter", "blob:none")
    git(path, "remote", "set-url", "--push", "origin", "read-only-do-not-push")
    return path


def repo_at(info, commit):
    path = open_cache(info)
    if commit == "latest":
        online(path, info, "fetch", "-q", "--depth=1", "--no-tags", "--filter=blob:none", "origin", "+refs/heads/16.0:refs/odoo-map/latest")
        return path, "refs/odoo-map/latest"
    if git(path, "rev-parse", "-q", "--verify", "refs/odoo-map/" + commit, check=False).returncode:
        online(path, info, "fetch", "-q", "--depth=1", "--no-tags", "--filter=blob:none", "origin", "+%s:refs/odoo-map/%s" % (commit, commit))
    return path, "refs/odoo-map/" + commit


def read_source(args, index, spot):
    module = spot.split("/")[0]
    info = source_of(index, module)
    try:
        path, ref = repo_at(info, "latest" if args.latest else info["commit"])
        return online(path, info, "show", "%s:%s%s" % (ref, info["prefix"], spot)).stdout.decode("utf-8-sig", "replace"), info
    except RuntimeError as exc:
        sys.exit("Could not read %s from %s.\n%s\nThe map itself still works without this access." % (spot, info["repo"], exc))


def cmd_code(args, index, listing):
    """Source of one method (or field) on a model, found by name so that moved lines do not matter."""
    found = [c for c in classes_of(index, args.model) if args.name in c["methods"] or args.name in c["fields"]]
    if not found:
        sys.exit("'%s' has no method or field '%s' in the code. Try: method %s %s" % (args.model, args.name, args.model, args.name))
    live = [c for c in found if listing and c["module"] in listing["set"]]
    chosen = [c for c in found if c["module"] == args.module] if args.module else (live or found)
    if not chosen:
        sys.exit("Module '%s' does not define it. Defined in: %s" % (args.module, ", ".join(c["module"] for c in found)))
    for c in chosen[:args.limit]:
        text, info = read_source(args, index, c["file"])
        lines = text.splitlines()
        print("\n### %s  [%s @ %s]" % (c["file"], info["repo"], "latest 16.0" if args.latest else info["commit"][:10]))
        shown = False
        for node in ast.walk(ast.parse(text)):
            if not (isinstance(node, ast.ClassDef) and node.name == c["cls"]):
                continue
            for part in node.body:
                names = [part.name] if isinstance(part, (ast.FunctionDef, ast.AsyncFunctionDef)) else [
                    t.id for t in getattr(part, "targets", []) if isinstance(t, ast.Name)]
                if args.name in names:
                    first = min([part.lineno] + [d.lineno for d in getattr(part, "decorator_list", [])])
                    print("lines %d-%d" % (first, part.end_lineno))
                    print("\n".join(lines[first - 1:part.end_lineno]))
                    shown = True
        if not shown:
            print("(not in this version of the file)")
    left = [c["module"] for c in found if c not in chosen[:args.limit]]
    if left:
        print("\nAlso defined in: %s (use --module NAME)" % ", ".join(left))


def cmd_file(args, index, listing):
    text, info = read_source(args, index, args.path)
    lines = text.splitlines()
    first, last = 1, min(len(lines), 200)
    if args.lines:
        first, last = (int(n) for n in args.lines.split("-"))
    print("### %s  [%s @ %s]  lines %d-%d of %d" % (args.path, info["repo"], "latest 16.0" if args.latest else info["commit"][:10],
                                                    first, min(last, len(lines)), len(lines)))
    print("\n".join(lines[first - 1:last]))


def cmd_fetch(args, index, listing):
    """Copy of the installed modules' code from GitHub. Used to compare a new package with its Docker image."""
    names = args.modules.split(",") if args.modules else (listing or {"modules": list(index["modules"])})["modules"]
    groups = collections.defaultdict(list)
    for m in names:
        info = source_of(index, m)
        groups[info["repo"]].append((m, info))
    out, release = os.path.abspath(args.out), index["meta"]["release"]
    mark = os.path.join(out, "odoo-map-release.txt")
    if os.path.isdir(out) and os.listdir(out):
        was = open(mark, encoding="utf-8").read().strip() if os.path.isfile(mark) else "something else"
        if was != release:
            sys.exit("%s already holds %s. Choose a new or empty folder, so old and new code do not mix." % (out, was))
    os.makedirs(out, exist_ok=True)
    with open(mark, "w", encoding="utf-8") as fh:
        fh.write(release + "\n")

    def one(item):
        """One repository: all its commits in one request, then all its files in one request."""
        repo, members = item
        try:
            path = open_cache(members[0][1])
            commits = sorted({i["commit"] for _, i in members})
            have = git(path, "for-each-ref", "--format=%(refname)", "refs/odoo-map").stdout.decode()
            need = [c for c in commits if c not in have]
            if need:
                online(path, members[0][1], "fetch", "-q", "--depth=1", "--no-tags", "--filter=blob:none", "origin",
                       *["+%s:refs/odoo-map/%s" % (c, c) for c in need])
            files = []
            for c in commits:
                part = [(m, i["prefix"] + m) for m, i in members if i["commit"] == c]
                listing = git(path, "ls-tree", "-r", "-z", c, "--", *[p for _, p in part]).stdout.decode("utf-8", "replace")
                for line in listing.split("\0"):
                    if line:
                        meta, name = line.split("\t", 1)
                        if name.endswith((".py", ".xml", ".js", ".csv")) and "/i18n/" not in name and "/static/lib/" not in name:
                            files.append((meta.split()[2], name))
            ids = "\n".join(sorted({f[0] for f in files})) + "\n"
            known = git(path, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").stdout.decode().split()
            missing = set(ids.split()) - set(known)
            if missing:
                online(path, members[0][1], "-c", "fetch.negotiationAlgorithm=noop", "fetch", "-q", "--no-tags", "--no-write-fetch-head",
                    "--filter=blob:none", "--stdin", "origin", data=("\n".join(sorted(missing)) + "\n").encode())
            blobs, at, content = git(path, "cat-file", "--batch", data=ids.encode()).stdout, 0, {}
            while at < len(blobs):
                end = blobs.index(b"\n", at)
                oid, _, size = blobs[at:end].decode().split()
                content[oid] = blobs[end + 1:end + 1 + int(size)]
                at = end + 2 + int(size)
            for oid, name in files:
                target = os.path.join(out, repo, *name.split("/"))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as fh:
                    fh.write(content[oid])
            return [m for m, _ in members], []
        except (RuntimeError, OSError, KeyError, ValueError) as exc:
            return [], [(m, (str(exc).splitlines() or ["unknown error"])[-1]) for m, _ in members]

    done, failed = [], []
    with ThreadPoolExecutor(6) as pool:
        for d, f in pool.map(one, groups.items()):
            done += d
            failed += f
    print("Code of %d of %d modules is in %s" % (len(done), len(names), out))
    for m, why in failed[:args.limit]:
        print("  not fetched: %s (%s)" % (m, why))
    if failed:
        sys.exit(1)


def cmd_find(args, index, listing):
    t = args.text.lower()
    hits = {"Models": sorted({c["model"] for c in index["classes"] if t in c["model"].lower()}),
            "Modules": sorted(m for m, i in index["modules"].items() if t in m.lower() or t in i["name"].lower()),
            "Views": sorted({v["id"] for v in index["views"] if t in v["id"].lower()})}
    if args.json:
        print(json.dumps(hits, indent=1))
        return
    for title, names in hits.items():
        print("%s: %d" % (title, len(names)))
        for n in names[:args.limit]:
            print("  " + n)
        if len(names) > args.limit:
            print("  ... %d more" % (len(names) - args.limit))


def cmd_stats(args, index, listing):
    cl, vw = index["classes"], index["views"]
    ids = {v["id"] for v in vw}
    names = {c["model"] for c in cl if not c["extends"]}
    print(json.dumps(index["meta"], indent=1))
    print("modules %d | model classes %d (%d extend a model) | views %d (%d build on another)" % (
        len(index["modules"]), len(cl), sum(c["extends"] for c in cl), len(vw), sum(bool(v["inherit"]) for v in vw)))
    if listing:
        print("installed list: %d modules as of %s" % (len(listing["modules"]), listing["date"]))
    print("classes in files their module does not load: %d | views in files not in the manifest: %d" % (
        sum(not c["loaded"] for c in cl), sum(not v["loaded"] for v in vw)))
    lost_models = sorted({c["model"] for c in cl if c["extends"] and c["model"] not in names})
    lost_views = sorted({v["inherit"] for v in vw if v["inherit"] and v["inherit"] not in ids})
    lost_deps = sorted({d for i in index["modules"].values() for d in i["depends"] if d not in index["modules"]})
    for title, items in (("extended models with no definition here", lost_models),
                         ("parent views with no definition here", lost_views),
                         ("dependencies not in this release", lost_deps)):
        print("%s: %d  %s" % (title, len(items), ", ".join(items[:args.limit])))
    print("problems: %d" % len(index["problems"]))
    for origin, rel, line, why in index["problems"][:args.limit]:
        print("  %s %s:%s %s" % (origin, rel, line, why))


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--release-dir", help="folder with odoo-index.json (default: the folder of this script)")
    common.add_argument("--limit", type=int, default=60)
    common.add_argument("--json", action="store_true")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("build", parents=[common])
    s.add_argument("--core", required=True)
    s.add_argument("--addons", required=True)
    s.add_argument("--workers", type=int, default=4)
    s = sub.add_parser("installed", parents=[common])
    s.add_argument("--file", required=True)
    s.add_argument("--date", required=True)
    for name, params in (("model", ["model"]), ("method", ["model", "name"]), ("field", ["model", "name"]),
                         ("view", ["id"]), ("views", ["model"]), ("module", ["name"]), ("find", ["text"]), ("stats", []),
                         ("code", ["model", "name"]), ("file", ["path"]), ("fetch", [])):
        s = sub.add_parser(name, parents=[common])
        for param in params:
            s.add_argument(param)
        if name in ("code", "file"):
            s.add_argument("--latest", action="store_true", help="newest 16.0 branch instead of the released version")
        if name == "code":
            s.add_argument("--module", help="only this module")
        if name == "file":
            s.add_argument("--lines", help="for example 40-80 (default: the first 200)")
        if name == "fetch":
            s.add_argument("--out", required=True, help="folder to write to")
            s.add_argument("--modules", help="comma-separated names (default: the installed list)")
    args = ap.parse_args()
    if args.cmd == "build" and not args.release_dir:
        ap.error("build needs --release-dir")
    if args.cmd in ("build", "installed"):
        globals()[args.cmd](args)
    else:
        globals()["cmd_" + args.cmd](args, *load(args))


if __name__ == "__main__":
    main()
