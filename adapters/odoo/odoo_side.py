"""
The part of the upgrade and regression checks (regression.py) that runs inside Odoo, in the Gate 2 sandbox:

    odoo shell -d <throwaway database> ... < odoo_side.py        with CA_SIDE=<file>: {"step": ..., what the step needs}

  data    in the old version: makes test records with a value in every stored field the module has, and counts what is there
  after   in the upgraded database: counts again, and looks for data the new version cannot hold
  tests   runs chosen tests with every installed module loaded, so that the change is part of what they test

The answer is written as JSON to the file CA_SIDE + ".out". Nothing is judged here. Runs on Odoo 16.0 (Python 3.9) and newer.
"""
import json
import os

MAGIC = {"id", "display_name", "create_uid", "create_date", "write_uid", "write_date", "__last_update"}
NOT_MADE = {"one2many", "reference", "many2one_reference", "json", "properties", "properties_definition"}
CONTEXT = {"tracking_disable": True, "mail_create_nolog": True, "mail_create_nosubscribe": True, "mail_notrack": True,
           "no_reset_password": True, "active_test": False}
PIXEL = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
MAX_SELECTION = 10                                       # records of one model, to have each value of its selection fields once


def said(error):
    """The first line of an error, as text."""
    return f"{type(error).__name__}: {(str(error).strip().splitlines() or [''])[0]}"[:300]


def owned_fields(env, module):
    """{model: [names]} of the fields this module defines, in its own models and in models it extends."""
    env.cr.execute("SELECT f.model, f.name FROM ir_model_data d JOIN ir_model_fields f ON f.id = d.res_id "
                   "WHERE d.module = %s AND d.model = 'ir.model.fields' ORDER BY f.model, f.id", (module,))
    out = {}
    for model, name in env.cr.fetchall():
        out.setdefault(model, []).append(name)
    return out


def place(model, field):
    """Where the field's data is: a column, the table of a many2many, or attachments. None: it stores nothing of its own."""
    if not field.store or field.name in MAGIC:
        return None
    if field.type == "many2many":
        return {"kind": "relation", "table": field.relation, "column": field.column1}
    if field.type == "binary" and getattr(field, "attachment", False):
        return {"kind": "attachment", "model": model._name, "field": field.name}
    return {"kind": "column", "table": model._table, "column": field.name} if field.column_type else None


def kept_here(model):
    """Models that keep records: no wizard, no abstract model, no database view."""
    return model._auto and not model._abstract and not model._transient


def definition(env, field):
    """What decides which data a field can hold, to see whether the new version changed it."""
    keys = sorted(str(k) for k in field.get_values(env)) if field.type == "selection" and isinstance(field.selection, (list, tuple)) else []
    return [field.type, bool(field.required), getattr(field, "size", None) or 0, getattr(field, "comodel_name", None) or "", bool(getattr(field, "company_dependent", False)), keys]


def scope_of(env, module):
    """{model: {"table", "own", "fields": {name: {place, "definition", "computed"}}}}: everything the module stores."""
    out = {}
    for name, fields in owned_fields(env, module).items():
        if name not in env.registry:
            continue
        model = env[name]
        if not kept_here(model):
            continue
        places = {f: place(model, model._fields[f]) for f in fields if f in model._fields and model._fields[f].type != "one2many"}
        # a field that another table holds (res.users has the fields of res.partner) is counted there
        places = {f: {**p, "definition": definition(env, model._fields[f]), "computed": bool(model._fields[f].compute and model._fields[f].readonly)}
                  for f, p in places.items() if p and not model._fields[f].inherited}
        own = getattr(model, "_original_module", None) == module
        if places or own:
            out[name] = {"table": model._table, "own": own, "fields": places}
    return out


def exists(cr, table, column=None):
    cr.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s"
               + (" AND column_name = %s" if column else "") + " LIMIT 1", (table, column) if column else (table,))
    return bool(cr.fetchone())


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def count_data(cr, scope):
    """{model: {"rows": n, "fields": {name: how many records have a value}}}. None: the table or column is gone."""
    out = {}
    for model, m in scope.items():
        there, counts = exists(cr, m["table"]), {}
        rows = None
        if there:
            cr.execute(f"SELECT count(*) FROM {quoted(m['table'])}")
            rows = cr.fetchone()[0]
        for name, p in m["fields"].items():
            if p["kind"] == "attachment":
                cr.execute("SELECT count(*) FROM ir_attachment WHERE res_model = %s AND res_field = %s", (p["model"], p["field"]))
            elif not exists(cr, p["table"], p["column"]):
                counts[name] = None
                continue
            elif p["kind"] == "relation":
                cr.execute(f"SELECT count(*) FROM {quoted(p['table'])}")
            else:
                cr.execute(f"SELECT count({quoted(p['column'])}) FROM {quoted(p['table'])}")
            counts[name] = cr.fetchone()[0]
        out[model] = {"rows": rows, "fields": counts}
    return out


class Maker:
    """Makes records with plausible values. Each attempt has a savepoint of its own, so a refused one leaves nothing."""

    def __init__(self, env):
        self.env = env(context={**env.context, **CONTEXT})
        self.problems = []

    def attempt(self, what):
        """(result, "") of what(), or (None, the reason it was refused)."""
        try:
            with self.env.cr.savepoint():
                result = what()
                self.env.flush_all()
            return result, ""
        except Exception as e:                             # whatever the module's code raises: it is reported, never hidden
            self.env.invalidate_all()
            return None, said(e)

    def linked(self, field, depth):
        """A record for a link to another model: one that is there, else a new one."""
        other = self.env[field.comodel_name]
        domain = field.domain if isinstance(getattr(field, "domain", None), list) else []
        for d in (domain, []):
            found, _ = self.attempt(lambda d=d: other.search(d, limit=1, order="id"))
            if found:
                return found
        return self.record(other, 0, [], depth + 1)[0] if depth < 2 and kept_here(other) else None

    def value(self, field, i, depth):
        """The value of a field in record number i, or None when none can be made up."""
        from odoo import fields
        kind = field.type
        if kind == "char":
            text = f"Upgrade test {field.name} {i + 1}"
            return text[:field.size] if getattr(field, "size", None) else text
        if kind in ("text", "html"):
            return f"Upgrade test {field.name} {i + 1}" + ("\nsecond line" if kind == "text" else "")
        if kind == "selection":
            keys = field.get_values(self.env)
            return keys[i % len(keys)] if keys else None
        if kind == "date":
            return fields.Date.today()
        if kind == "datetime":
            return fields.Datetime.now()
        if kind == "binary":
            try:
                from odoo.tools.binary import BinaryBytes
            except ImportError:
                return PIXEL
            import base64
            return BinaryBytes(base64.b64decode(PIXEL))
        if kind in ("many2one", "many2many"):
            other = self.linked(field, depth)
            return None if not other else other.id if kind == "many2one" else [(6, 0, other.ids)]
        return {"integer": i + 1, "float": i + 1.5, "monetary": i + 1.5, "boolean": i % 2 == 0}.get(kind)

    def needed(self, model, given, i, depth):
        """The required fields Odoo has no default for, and the name, which many models ask for without saying so."""
        named = model._rec_name if model._rec_name in model._fields and model._fields[model._rec_name].type == "char" else ""
        names = [n for n, f in model._fields.items() if (f.required or n == named) and f.store and n not in given and n not in MAGIC
                 and f.type not in NOT_MADE and not f.related and not (f.compute and f.readonly)]
        defaults = model.default_get(names) if names else {}
        inherited = set(model._inherits.values())               # made by Odoo itself (res.users makes its res.partner)
        return {n: v for n in names if n not in defaults and n not in inherited
                for v in [self.value(model._fields[n], i, depth)] if v is not None}

    def record(self, model, i, names, depth=0, same_as=None):
        """One record with a value in each of these fields: at once, or, when that is refused, one field after the other.
        Returns (the record or None, the reasons of what was refused)."""
        refused = []

        def make(wanted):
            values = same_as if same_as is not None else {
                n: v for n in wanted for v in [self.value(model._fields[n], i, depth)] if v is not None}
            return model.create([{**values, **self.needed(model, values, i, depth)}]), values
        made, why = self.attempt(lambda: make(names))
        if made:
            return made[0], refused
        if same_as is not None:
            return None, [why]                                  # the module forbids duplicates: nothing to report
        if not names:
            return None, [why]
        made, why = self.attempt(lambda: make([]))
        if not made:                                            # then a record that is there already gets the values
            there, _ = self.attempt(lambda: model.search([], limit=1, offset=i, order="id"))
            if not there:
                return None, [why]
            made = [there]
        for n in names:
            def write(n=n):
                value = self.value(model._fields[n], i, depth)
                if value is not None:
                    made[0].write({n: value})
            _, why = self.attempt(write)
            if why:
                refused.append(f"{n}: {why}")
        return made[0], refused


def make_data(env, a):
    """The step "data": the module's own preparation first (tests/upgrade_data.py), then the made-up records."""
    answer = {"problems": [], "refused": {}}
    maker = Maker(env)
    if a.get("hook"):
        try:
            with open(a["hook"], encoding="utf-8") as f:
                space = {"__name__": "upgrade_data"}
                exec(compile(f.read(), "tests/upgrade_data.py", "exec"), space)
            space["prepare"](env)
            env.flush_all()
            env.cr.commit()
        except Exception as e:
            env.cr.rollback()
            env.invalidate_all()
            answer["problems"].append(f"tests/upgrade_data.py failed in the old version: {said(e)}")
            return answer
    scope = scope_of(env, a["module"])
    ids = {}
    for name, m in scope.items():
        model = maker.env[name]
        names = [n for n in m["fields"] if model._fields[n].type not in NOT_MADE and not model._fields[n].related
                 and not (model._fields[n].compute and model._fields[n].readonly)]
        choices = [len(model._fields[n].get_values(maker.env)) for n in names if model._fields[n].type == "selection"]
        first = None
        for i in range(max(3, min(max(choices, default=0), MAX_SELECTION))):
            record, refused = maker.record(model, i, names)
            if record:
                ids.setdefault(name, []).append(record.id)
                first = first or record
            if refused:
                answer["refused"].setdefault(name, []).extend(x for x in refused if x not in answer["refused"].get(name, []))
        if first:
            # the same values twice, as old data often has them: a new rule that forbids it then meets such records
            same = {n: v for n in names for v in [maker.value(model._fields[n], 0, 0)] if v is not None}
            twin, _ = maker.record(model, 0, names, same_as=same)
            if twin:
                ids[name].append(twin.id)
    env.flush_all()
    env.cr.commit()
    return {**answer, "scope": scope, "ids": ids, "counts": count_data(env.cr, scope)}


def look_after(env, a):
    """The step "after": the same counts, and what the new version cannot hold."""
    answer = {"counts": count_data(env.cr, a["scope"]), "gone": [], "wrong": []}
    for name, m in a["scope"].items():
        if name not in env.registry or not kept_here(env[name]):
            answer["gone"].append([name, ""])
            continue
        fields = env[name]._fields
        answer["gone"] += [[name, f] for f in m["fields"] if f not in fields or place(env[name], fields[f]) is None]
    now = scope_of(env, a["module"])
    answer["scope"] = now
    for name, m in now.items():
        model = env[name]
        for f, p in m["fields"].items():
            field = model._fields[f]
            if p["kind"] != "column" or not exists(env.cr, p["table"], p["column"]):
                continue
            if field.required:
                env.cr.execute(f"SELECT count(*) FROM {quoted(p['table'])} WHERE {quoted(p['column'])} IS NULL")
                empty = env.cr.fetchone()[0]
                if empty:
                    answer["wrong"].append(f"{name}.{f} is required now, but {empty} existing record(s) have no value")
            if field.type == "selection" and not getattr(field, "company_dependent", False):
                env.cr.execute(f"SELECT DISTINCT {quoted(p['column'])} FROM {quoted(p['table'])} WHERE {quoted(p['column'])} IS NOT NULL")
                unknown = sorted({str(v) for v, in env.cr.fetchall()} - {str(k) for k in field.get_values(env)})
                if unknown:
                    answer["wrong"].append(f"{name}.{f}: existing records hold {', '.join(map(repr, unknown[:5]))}, which is no choice any more")
    maker = Maker(env)
    for name, ids in a["ids"].items():
        if name not in env.registry:
            continue
        records = maker.env[name].browse(ids).exists()
        stored = [f for f in a["scope"][name]["fields"] if f in records._fields]
        own = [f for f in owned_fields(env, a["module"]).get(name, []) if f in records._fields]
        _, why = maker.attempt(lambda r=records, n=list(dict.fromkeys(stored + own)): r.read(n))
        if why:
            answer["wrong"].append(f"existing records of {name} cannot be read any more: {why}")
    env.cr.rollback()
    return answer


def run_tests(env, a):
    """The step "tests". What each test did is in the log, as in any other run of Odoo's tests."""
    from odoo.tests import loader
    from odoo.tools import config
    env.cr.rollback()                                           # holds nothing the tests could wait for
    config["test_enable"], config["test_tags"] = True, a["tags"]
    registry = env.registry
    for position in ("at_install", "post_install"):
        suite = loader.make_suite(a["modules"], position)
        # 20.0 runs at_install tests while the registry is not ready yet; its own odoo.tests.shell does the same as here
        early = {n: getattr(registry, n) for n in ("loaded", "ready") if position == "at_install" and hasattr(loader, "get_module_test_cases")}
        try:
            for n in early:
                setattr(registry, n, False)
            loader.run_suite(suite)
        finally:
            for n, value in early.items():
                setattr(registry, n, value)
    return {"ran": True}


with open(os.environ["CA_SIDE"], encoding="utf-8") as _f:
    _asked = json.load(_f)
_answer = {"data": make_data, "after": look_after, "tests": run_tests}[_asked["step"]](env, _asked)      # noqa: F821  (the shell's env)
with open(os.environ["CA_SIDE"] + ".out", "w", encoding="utf-8") as _f:
    json.dump(_answer, _f)
