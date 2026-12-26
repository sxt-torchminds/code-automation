"""
What a person needs to bring a merged change to production: the module and its version, install or upgrade, new Python packages, new user
groups, and the OCA or Enterprise modules it needs.

The runner reads this from the module as it was before the run and as it is merged now, not from what the agent says (stages.py, retro).
The run report shows it with the release notes, and remember files both below the as-built spec in the client's memory. It is information:
nothing here can make a stage fail.
"""
import ast
import csv
import io
import re
import xml.etree.ElementTree as ET

UNKNOWN = "not recorded"
MAX_FILE = 2_000_000
MAX_NAMES = 30                      # per line of the text


def plain(text, limit=120):
    """One line of text without signs that mean something in Markdown or HTML."""
    return re.sub(r"\s+", " ", re.sub(r"[`*<>\[\]|\\]", " ", str(text))).strip()[:limit]


def texts(value):
    return [x for x in value if isinstance(x, str)] if isinstance(value, (list, tuple)) else []


def groups_in(module, name, text):
    """The user groups that one data file of the module makes: {xmlid: name}. A record of another module (base.group_user) is not one of them."""
    found = {}
    if name.endswith(".csv"):
        rows = [(r.get("id"), r.get("name")) for r in csv.DictReader(io.StringIO(text.lstrip("\ufeff")))]
    else:
        rows = [(r.get("id"), next(("".join(x.itertext()) for x in r.findall("field") if x.get("name") == "name"), ""))
                for r in ET.fromstring(text.encode("utf-8")).iter("record") if r.get("model") == "res.groups"]
    for xmlid, title in rows:
        owner, _, short = str(xmlid or "").rpartition(".")
        if short and owner in ("", module):
            found[f"{module}.{plain(short)}"] = plain(title or "") or plain(short)
    return found


def look(module, names, read):
    """What matters for a deployment in one state of the module. names: its files, relative to its folder; read(name): the text of one, or
    None. None when there is no module, or its manifest cannot be read."""
    try:
        manifest = ast.literal_eval((read("__manifest__.py") or "").strip()) if "__manifest__.py" in names else None
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        manifest = None
    if not isinstance(manifest, dict):
        return None
    groups = {}
    for name in texts(manifest.get("data")):
        if name in names and (name.endswith(".xml") or name.rsplit("/", 1)[-1] == "res.groups.csv"):
            text = read(name) or ""
            try:
                groups.update(groups_in(module, name, text) if len(text) <= MAX_FILE else {})
            except (ET.ParseError, csv.Error, ValueError):
                continue                                    # Gate 2 judges the file; here it only has nothing to say
    needs = manifest.get("external_dependencies")
    needs = needs if isinstance(needs, dict) else {}
    return {"version": plain(manifest.get("version") or ""), "python": texts(needs.get("python")), "programs": texts(needs.get("bin")),
            "scripts": sorted({m[1] for m in (re.match(r"(?:migrations|upgrades)/([^/]+)/[^/]+\.py$", n) for n in names) if m}), "groups": groups}


def listed(items):
    items = list(items)
    return ", ".join(items[:MAX_NAMES]) + (f" and {len(items) - MAX_NAMES} more" if len(items) > MAX_NAMES else "")


def code(name):
    """A name as code: only a backtick or a line break could end that."""
    return "`" + re.sub(r"[`\s]+", " ", str(name)).strip()[:120] + "`"


def markdown(module, now, was, before_known, oca=(), enterprise=(), packages=()):
    """The text people read, a Markdown list. now, was: look() of the module as merged and as it was before the run (None: it was not there);
    before_known: whether that is known at all. oca, enterprise: the modules it depends on, as Gate 2 found them (None: not recorded);
    packages: the Python packages of those OCA modules, [{requirement, module}]."""
    new = "New " if before_known else ""
    label = lambda text: f"**{new}{text}**" if new else f"**{text[0].upper()}{text[1:]}**"                                     # noqa: E731
    old = was or {"version": "", "python": [], "programs": [], "scripts": [], "groups": {}}
    more = lambda key: [x for x in now[key] if x not in old[key]]                                                             # noqa: E731
    lines = [f"**Module:** `{module}`, version {now['version'] or UNKNOWN}"]
    if not before_known:
        lines.append(f"**Install or upgrade:** what was there before this run is {UNKNOWN}. Install the module where the database does not have it "
                     f"yet (`-i {module}`), otherwise upgrade it (`-u {module}`).")
    elif was is None:
        lines.append(f"**Install:** the module is new. Put its code on the server, update the apps list and install it (`-i {module}`).")
    else:
        scripts = more("scripts")
        lines.append(f"**Upgrade:** the module was at version {was['version'] or UNKNOWN} before this run. Put the new code on the server and upgrade "
                     f"the module (`-u {module}`)."
                     + (" The version number is the same, so check afterwards that the upgrade really ran." if was["version"] == now["version"] else "")
                     + (f" Its migration script for {plain(scripts[0])} runs by itself." if len(scripts) == 1 else
                        f" Its migration scripts for {listed(plain(s) for s in scripts)} run by themselves." if scripts else ""))
    python, programs, groups = more("python"), more("programs"), more("groups")
    lines.append(f"{label('Python packages:')} " + (f"{listed(map(code, python))}. Install them on the Odoo server first." if python else "none"))
    if programs:
        lines.append(f"{label('programs on the server:')} {listed(map(code, programs))}. Install them first.")
    lines.append(f"{label('user groups:')} " + (listed(f"{now['groups'][g]} (`{g}`)" for g in groups)
                                               + ". Decide who gets them, in Odoo under Settings, Users." if groups else "none"))
    if oca is None:
        lines.append(f"**OCA modules:** {UNKNOWN}")
    elif oca:
        lines.append("**OCA modules to install first:** " + listed(f"`{plain(d.get('module', ''))}` (OCA/{plain(d.get('repo', ''))} at "
                                                                    f"`{plain(d.get('commit', ''))[:12] or UNKNOWN}`)" for d in oca) + "."
                     + (" Python packages they need: " + listed(f"{code(p['requirement'])} ({code(p['module'])})" for p in packages) + "." if packages else ""))
    if enterprise:
        lines.append(f"**Odoo Enterprise is needed:** {listed(code(d.get('module', '')) for d in enterprise)}")
    return "\n".join(f"- {line}" for line in lines)


def notes(text):
    """The release notes without a title of their own: they get one where they are shown."""
    return re.sub(r"\A\s*(?:#{1,6}[ \t]*release notes[ \t]*:?[ \t]*#*|\*\*release notes:?\*\*:?|release notes:?[ \t]*\n[=-]{3,})[ \t]*(?:\n|\Z)",
                  "", text.replace("\r\n", "\n"), flags=re.I).strip()


def below_spec(spec, release_notes, deployment):
    """The as-built spec as remember files it: with the release notes and what a deployment needs below it."""
    spec, fence = spec.replace("\r\n", "\n").strip(), ""
    for line in spec.split("\n"):                           # a code block the spec left open would swallow what follows
        mark = re.match(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if mark and not fence:
            fence = mark[1]
        elif mark and mark[1].startswith(fence) and not mark[2].strip():
            fence = ""
    return "\n\n".join([spec + (f"\n{fence}" if fence else ""), "# Release notes", notes(release_notes) or UNKNOWN,
                        "# Deployment", deployment.replace("\r\n", "\n").strip() or UNKNOWN])
