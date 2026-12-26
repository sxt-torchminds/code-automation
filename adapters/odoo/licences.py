"""
The licence warning: a module that depends, directly or through other modules, on one whose licence may ask the same licence of it.

It is a warning for a person, never a block and no legal advice. Gate 2 (check.py) judges the manifests of a finished change, the
runner (stages.py) the dependencies a draft proposes. People see it at Gate 1, in the pull request, at Gate 3 and in the run report.

Where the table comes from (read in December 2026):
  - Odoo Apps, FAQ (https://apps.odoo.com/apps/faq): the table of licences and the licences their dependencies may have. LGPL-3, OPL-1,
    OEEL-1, "Other proprietary" and "Other OSI approved licence" do not have AGPL-3 or GPL-3 in it.
  - OCA, FAQ (https://odoo-community.org/resources/faq): closed source modules may not depend on AGPL ones.
  - The licences themselves: a work based on an AGPL-3 or GPL-3 one is passed on under the same licence (section 5c of both). GPL-3 and
    AGPL-3 allow being combined (section 13 of both), so GPL on AGPL is not named here, although Odoo's table leaves it out.

Not judged: standard Odoo (LGPL-3) and dependencies under GPL-2, whether the software is passed on to anybody at all (which decides a
lot), and the client's other modules that depend on the changed one.
"""
import re

GPL_3 = {"GPL-3", "GPL-3 or any later version", "GPL-3 or later", "GPL-2 or any later version", "GPL-2 or later"}
# Odoo's own names (base/models/ir_module.py, the same on 16.0 and 20.0), and two short ones that Gate 2 accepted before
KNOWN = {"LGPL-3", "AGPL-3", "GPL-2", "OEEL-1", "OPL-1", "Other OSI approved licence", "Other proprietary", *GPL_3}
# A dependency under this licence: (what the module may have to be under too, the licences for which there is nothing to say)
COPYLEFT = {"AGPL-3": ("AGPL-3", {"AGPL-3", *GPL_3})}
COPYLEFT.update({name: ("GPL-3", {"AGPL-3", *GPL_3}) for name in GPL_3 if name.startswith("GPL-3")})

MAX_FINDINGS = 50
INTRO = ("This is a warning, not legal advice, and it stops nothing. The person responsible for licences decides: keep it, give the module "
         "another licence, or build it without the dependency.")


def plain(text, limit=60):
    return re.sub(r"\s+", " ", str(text)).strip()[:limit]


def licence_of(data):
    """The licence a manifest states, as text; "" when it states none, or something that is no text."""
    value = (data or {}).get("license")
    return plain(value) if isinstance(value, str) else ""


def came_from(entry):
    return {"oca": f"OCA/{entry.get('repo', '')}", "enterprise": "Odoo Enterprise"}.get(entry["source"], "the client's repository")


def nearest(module, own, depends, index):
    """[(name, through which modules, problem)]: the dependencies to name. Beyond one that is named, nothing is looked at: what follows
    is that one's matter."""
    out, seen = [], {module}
    todo = [(d, []) for d in depends if isinstance(d, str)] if isinstance(depends, list) else []
    while todo:
        name, via = todo.pop(0)
        entry = index.get(name)
        if name in seen or not entry or entry["source"] == "odoo":
            continue
        seen.add(name)
        licence = licence_of(entry["data"])
        if licence not in KNOWN:
            out.append((name, via, "unknown"))
        elif licence in COPYLEFT and own not in COPYLEFT[licence][1]:
            out.append((name, via, "copyleft"))
            continue
        further = entry["data"].get("depends")
        todo += [(d, [*via, name]) for d in further if isinstance(d, str)] if isinstance(further, list) else []
    return out


def judge(module, manifest, index, before=None):
    """What a person should know about the licences of this module's dependencies: [{module, license, from, via, own, problem, before, text}].
    index: {name: {"source": odoo, enterprise, repo or oca, "repo": the OCA repository, "data": manifest}}. before: the module's manifest
    as it was, to tell what is new. problem: copyleft, or unknown (no licence, or one that Odoo does not know)."""
    own = licence_of(manifest)
    old = {(name, problem) for name, _, problem in nearest(module, licence_of(before), before.get("depends"), index)} if before else set()
    found = []
    for name, via, problem in nearest(module, own, (manifest or {}).get("depends"), index):
        entry = index[name]
        licence, where, was = licence_of(entry["data"]), came_from(entry), (name, problem) in old
        if problem == "unknown":
            text = (f'{name} ({where}) names the licence "{licence}", which is not one of Odoo\'s' if licence else f"{name} ({where}) states no licence")
            text += f", so nobody can see here what it asks of {module}, which depends on it{through(via)}."
        else:
            start = f"{module} is under {own} and depends" if own else f"The licence of {module} is not stated. It depends"
            text = f"{start}{through(via)} on {name} ({licence}, {where}), so it may have to be under {COPYLEFT[licence][0]} too."
        found.append({"module": name, "license": licence, "from": where, "via": via, "own": own, "problem": problem, "before": was,
                      "text": text + (" This was so before the change." if was else "")})
    return sorted(found, key=lambda f: (f["before"], f["problem"] != "copyleft", f["module"]))[:MAX_FINDINGS]


def through(via):
    return f", through {', '.join(via[:5])}," if via else ""


def changed(module, approved, own):
    """The build gave the module another licence than the specification a person approved."""
    if not approved or approved == own:
        return []
    return [{"module": module, "license": own, "from": "", "via": [], "own": own, "problem": "changed", "before": False,
             "text": f"The manifest of {module} says {own or 'no licence'}, but the specification approved at Gate 1 says {approved}."}]


def markdown(found):
    """For the pull request; "" when there is nothing to say."""
    escaped = lambda text: re.sub(r"([\\`*<>|\[\]])", r"\\\1", text)                                                       # noqa: E731
    return f"## Licences to check\n\n{INTRO}\n\n" + "\n".join(f"- {escaped(f['text'])}" for f in found) + "\n\n" if found else ""
