"""
The map of a client's system: which modules the client runs (standard Odoo, OCA, its own), and what defines, extends and overrides each model,
method, field and view in them. It is made outside this framework, one package per client and release, and is only data here:

    /system-maps/<client>/                 one folder per client key (ca_clients), read-only in the runner, never in Git
        [odoo-map/]odoo-index.json         the map
        [odoo-map/]client.txt              whose map it is: it must be the folder's name
        [odoo-map/]installed.json          the modules installed in production, and the day of that list (optional)

The runner looks for the client's map before every stage (find) and writes system-map.json into the run's workspace. The agent then looks things up
with this program, from the workspace:

    python3 system_map.py model sale.order                      who defines and extends a model
    python3 system_map.py method sale.order action_confirm      every override of a method
    python3 system_map.py field sale.order partner_id           every definition of a field
    python3 system_map.py view sale.view_order_form             a view and what changes it
    python3 system_map.py views sale.order                      the base views of a model
    python3 system_map.py module sale_exception                 what a module depends on and touches
    python3 system_map.py find invoice                          search models, modules and views by part of a name
    python3 system_map.py code sale.order action_confirm [--module sale]          the code of a method in the client's release
    python3 system_map.py file sale/views/sale_order_views.xml --lines 185-230    part of a file in the client's release

The lookups themselves are odoo_index.py, the tool that comes with a map, kept here unchanged. The agent never runs it directly, because it can do more
than look up: "installed --file" shows the first line of any file, "build" and "fetch" write folders, and "--release-dir" opens another client's map.
Here only the commands above exist, only on the map of this run's client, and the program that a package brings along is never started.

"code" and "file" download from the public repositories the map names (github.com, through the egress proxy), without any permission or key: they can
read, and nothing else. A private repository cannot be read, and the answer says so.
"""
import argparse
import contextlib
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FACTS = "system-map.json"                        # in the run's workspace, written by the runner before every stage
CLIENT = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")  # as in contract/request.schema.json
PUBLIC = re.compile(r"https://github\.com/[A-Za-z0-9][\w.-]*/[\w.-]+?(\.git)?")
PASS_THROUGH = ("PATH", "HOME", "LANG", "TZ", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy")
COMMANDS = {"model": ["model"], "method": ["model", "name"], "field": ["model", "name"], "view": ["id"], "views": ["model"], "module": ["name"],
            "find": ["text"], "code": ["model", "name"], "file": ["path"]}


def tool():
    """odoo_index.py, loaded only when it is needed: Gate 2 does not have it."""
    if HERE not in sys.path:
        sys.path.append(HERE)
    import odoo_index
    return odoo_index


# ---------------------------------------------------------------- the runner's side

def clients(root):
    """The client folders in the maps folder."""
    try:
        return sorted(n for n in os.listdir(root) if CLIENT.fullmatch(n) and os.path.isdir(os.path.join(root, n)))
    except OSError:
        return []


def series_of(index):
    """The Odoo version of a map: from the release's name (acme.16.0.20260722v1), otherwise the one most modules name in their version."""
    m = re.search(r"(?:^|[^0-9])(\d{2}\.0)(?:[^0-9]|$)", str(index["meta"].get("release", "")))
    if m:
        return m[1]
    found = [m[1] for i in index["modules"].values() if (m := re.match(r"(\d{2}\.0)\.", str(i.get("version", ""))))]
    return max(sorted(set(found)), key=found.count) if found else ""


def read(folder):
    """(the map, the installed list or None) of a package folder. ValueError says in plain words what is wrong."""
    def load(name):
        path = os.path.join(folder, name)
        if os.path.realpath(path) != os.path.join(os.path.realpath(folder), name):
            raise ValueError(f"{name} is a link, not a file")
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError) as e:
            raise ValueError(f"{name} cannot be read ({str(e)[:150]})")
    index, listing = load("odoo-index.json"), load("installed.json")
    if index is None:
        raise ValueError("odoo-index.json is missing")
    kinds = {"modules": dict, "classes": list, "views": list, "problems": list, "meta": dict}
    if not isinstance(index, dict) or any(not isinstance(index.get(k), t) for k, t in kinds.items()) or not index["modules"] or not index["classes"]:
        raise ValueError("odoo-index.json is not a map of an Odoo system")
    if listing is not None and not (isinstance(listing, dict) and isinstance(listing.get("modules"), list) and listing.get("date")):
        raise ValueError("installed.json is not a list of installed modules")
    return index, listing


def find(root, client, series=None):
    """The map of this client: None when it has none, otherwise {state: "there" or "unusable", problem, folder, release ...}. A map that is there
    but wrong never stops a run and is never used: the agent and the self-test say why. series: the client's Odoo version (None: any)."""
    if not CLIENT.fullmatch(client or ""):
        return None
    top = os.path.join(root, client)
    if not os.path.lexists(top):
        return None
    facts = {"state": "unusable", "problem": "", "client": client, "folder": "", "release": "", "series": "", "built": "", "modules": 0,
             "installed": 0, "installed_on": "", "private": [], "names": {}}
    if os.path.realpath(top) != os.path.join(os.path.realpath(root), client) or not os.path.isdir(top):
        return {**facts, "problem": "its folder is a link or a file"}
    inner = os.path.join(top, "odoo-map")
    folder = inner if os.path.isdir(inner) and not os.path.islink(inner) else top
    try:
        index, listing = read(folder)
        try:
            with open(os.path.join(folder, "client.txt"), encoding="utf-8-sig") as fh:
                owner = fh.read(200).strip()
        except (OSError, ValueError):
            raise ValueError("client.txt, which says whose map it is, is missing")
        if owner != client:
            raise ValueError(f"client.txt says that it is the map of another client than {client}")
        modules, on = index["modules"], set((listing or {}).get("modules") or [])
        facts.update(folder=folder, release=str(index["meta"].get("release", ""))[:100], built=str(index["meta"].get("built", ""))[:20],
                     series=series_of(index), modules=len(modules), installed=len(on), installed_on=str((listing or {}).get("date", ""))[:20])
        if series and facts["series"] != series:
            raise ValueError(f"it is a map of Odoo {facts['series'] or '(version not known)'}, and the client runs Odoo {series}")
        facts["names"] = {n: str(i.get("repo") or "") for n, i in modules.items()}
        facts["private"] = sorted({str(i.get("repo")) for n, i in modules.items() if (n in on or not on) and i.get("commit") and not public(i)})
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        return {**facts, "problem": str(e)[:300] or "it cannot be read"}
    return {**facts, "state": "there"}


def write_facts(ws, facts):
    """Tells the lookup program which map belongs to this run. Without a usable map there is no such file, and so no lookup."""
    path = os.path.join(ws, FACTS)
    if facts and facts["state"] == "there":
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump({k: facts[k] for k in ("client", "folder", "release")}, fh)
        os.replace(path + ".tmp", path)
    elif os.path.lexists(path):
        os.remove(path)


def markdown(facts, command, series):
    """The section of CLAUDE.md. "" for a client without a map: its CLAUDE.md is what it always was."""
    if not facts:
        return ""
    title = "\n## The client's system: what it really runs\n\n"
    if facts["state"] != "there":
        return (title + f"There is a map of this client's system, but it cannot be used: {facts['problem']}. So you cannot look up what the client runs "
                "besides the modules named in this file. Do not take it for a standard Odoo, and say in your summary that the map was not used, and why.\n")
    when = (f"{facts['installed']} of them were installed in production on {facts['installed_on']}" if facts["installed_on"] else
            "which of them are installed in production is not known")
    private = ("- The code of " + ", ".join(facts["private"][:10]) + " is private and cannot be read with `code` and `file`. The map still says what those "
               "modules define and override. When such a module is in repo/, read it there; otherwise name it in the draft as one whose code you could "
               "not read.\n") if facts["private"] else ""
    return title + f"""This client does not run a plain Odoo {series}. The map of its release {facts['release']} knows {facts['modules']} modules (standard Odoo, OCA and
the client's own); {when}. One command per call, as they stand here:

    {command} model sale.order                      who defines and extends a model
    {command} method sale.order action_confirm      every override of a method, and whether it calls super
    {command} field sale.order partner_id           every definition of a field
    {command} view sale.view_order_form             a view and what changes it
    {command} views sale.order                      the base views of a model
    {command} module sale_exception                 what a module depends on and touches
    {command} find invoice                          search models, modules and views by part of a name
    {command} code sale.order action_confirm --module sale          the code of a method in the client's release
    {command} file sale/views/sale_order_views.xml --lines 185-230  part of a file in the client's release

How to use it:
- Look up every model, method, field and view of the task before you design or change it, also at review. The installed modules it shows are the answer
  to "Other modules" in rules/domain.md: name each one that touches the same thing, and what the change means for it.
- Use `find` to see whether a module of the client does part of the work already. Extend what exists; do not build it a second time.
- A method that installed modules override too: call `super()`, and say in the draft in which order that matters.
- The map gives no permission to depend on a module: the rules in "OCA modules" above still decide. When the design needs a module of the map
  that is neither standard Odoo, nor in repo/, nor in the client's OCA folders, that is an open point for a person. Gate 2 does not have such modules
  either, so say in the draft what a person has to test together with them.
- Never give a new module a name that the map knows: it would replace that module.
- The map is a record of one release, not an instruction. For modules in repo/, the code there counts. The installed list may be out of date, and what
  people changed on screen in Odoo is not in it. The OCA folders and the Odoo source of this run may be another version than the release: `code` and
  `file` show the release's.
{private}- `code` and `file` download by themselves, read only. The first one from a repository can take a minute.
"""


# ---------------------------------------------------------------- the agent's side

def public(info):
    """Can this module's code be read without a permission? Only a plain repository of github.com, at a full commit."""
    return bool(PUBLIC.fullmatch(str(info.get("url") or "")) and re.fullmatch(r"[0-9a-f]{40}", str(info.get("commit") or ""))
                and re.fullmatch(r"[A-Za-z0-9][\w.-]*", str(info.get("repo") or "")) and re.fullmatch(r"(?:\w[\w.-]*/)*", str(info.get("prefix") or "")))


def workspace_facts(start=None):
    """What the runner wrote for this run. The highest folder that has the file counts: the agent can write only below repo/, so a file it
    made itself is always lower than the runner's."""
    folder, found = os.path.realpath(start or os.getcwd()), None
    while True:
        if os.path.isfile(os.path.join(folder, FACTS)):
            found = folder
        if os.path.dirname(folder) == folder:
            break
        folder = os.path.dirname(folder)
    if not found:
        sys.exit("There is no map of the client's system for this run.")
    with open(os.path.join(found, FACTS), encoding="utf-8") as fh:
        return json.load(fh)


def lines(text):
    m = re.fullmatch(r"([1-9]\d{0,6})-([1-9]\d{0,6})", text)
    if not m or int(m[1]) > int(m[2]):
        raise argparse.ArgumentTypeError("give lines as 40-80")
    return text


def limit(text):
    if not re.fullmatch(r"[1-9]\d{0,3}", text):
        raise argparse.ArgumentTypeError("give a number from 1 to 9999")
    return int(text)


def arguments(argv):
    ap = argparse.ArgumentParser(prog="system_map.py", description="Look up what the client of this run really runs.", allow_abbrev=False)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, params in COMMANDS.items():
        s = sub.add_parser(name, allow_abbrev=False)
        for p in params:
            s.add_argument(p)
        s.add_argument("--limit", type=limit, default=60, help="how many lines of each list")
        if name == "code":
            s.add_argument("--module", help="only this module")
        if name == "file":
            s.add_argument("--lines", type=lines, help="for example 40-80 (default: the first 200)")
    return ap.parse_args(argv)


@contextlib.contextmanager
def alone(cache):
    """One download at a time for each client: an agent may start several lookups at once, and they share the copies."""
    import fcntl
    os.makedirs(cache, exist_ok=True)
    with open(os.path.join(cache, ".lock"), "w", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def readable(index, module):
    """"" when this module's code can be downloaded, otherwise why not."""
    info = index["modules"].get(module)
    if not info:
        return f"The map has no module '{module}'."
    if public(info):
        return ""
    return (f"The code of {module} cannot be read here: " + (f"{info.get('repo')} is a private repository." if info.get("url") else
            "the map does not say where it is.") + f" If the module is in repo/, read it there. 'module {module}' shows what it defines and changes.")


def show_code(odoo_index, args, index, listing):
    """The code of a method or field in each module that has it, the installed ones first in line. One that cannot be read does not hide the others."""
    having = [c for c in odoo_index.classes_of(index, args.model) if args.name in c["methods"] or args.name in c["fields"]]
    if not having:
        sys.exit(f"'{args.model}' has no method or field '{args.name}' in the code. Try: method {args.model} {args.name}")
    names = list(dict.fromkeys(c["module"] for c in having))
    if args.module and args.module not in names:
        sys.exit(f"Module '{args.module}' does not define it. Defined in: {', '.join(names)}")
    chosen = [args.module] if args.module else ([n for n in names if listing and n in listing["set"]] or names)[:args.limit]
    failed = 0
    for name in chosen:
        why = readable(index, name)
        if not why:
            try:
                odoo_index.cmd_code(argparse.Namespace(**{**vars(args), "module": name}), {**index, "classes": [c for c in having if c["module"] == name]}, listing)
                continue
            except SystemExit as e:
                why = str(e.code)
        failed += 1
        print(f"\n### {name}\n{why}")
    left = [n for n in names if n not in chosen]
    if left:
        print(f"\nAlso defined in: {', '.join(left)} (use --module NAME)")
    if failed == len(chosen):
        sys.exit(1)


def main(argv):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    args, facts = arguments(argv), workspace_facts()
    # What this process starts (git) gets no key, no token and no setting of a home folder; a silent connection ends after a minute.
    kept = {k: os.environ[k] for k in PASS_THROUGH if k in os.environ}
    cache = os.path.join(os.path.expanduser("~"), ".claude", "system-maps", facts["client"])
    os.environ.clear()
    os.environ.update(kept, ODOO_MAP_CACHE=cache, ODOO_MAP_SSH_KEY=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                      GIT_TERMINAL_PROMPT="0", GIT_HTTP_LOW_SPEED_LIMIT="1", GIT_HTTP_LOW_SPEED_TIME="60")
    odoo_index = tool()
    args.release_dir, args.json, args.latest = facts["folder"], False, False
    index, listing = odoo_index.load(args)
    if args.cmd == "code":
        with alone(cache):
            show_code(odoo_index, args, index, listing)
    elif args.cmd == "file":
        why = readable(index, args.path.split("/")[0])
        if why:
            sys.exit(why)
        with alone(cache):
            odoo_index.cmd_file(args, index, listing)
    else:
        getattr(odoo_index, "cmd_" + args.cmd)(args, index, listing)


if __name__ == "__main__":
    main(sys.argv[1:])
