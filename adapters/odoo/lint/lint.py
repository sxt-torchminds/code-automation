"""
The lint of Gate 2: OCA's own tools and rules (pylint-odoo, odoo-pre-commit-hooks, ruff) on one module.

OCA keeps the rules of each Odoo version in https://github.com/OCA/oca-addons-repo-template (read at commit 2ba2d831, December
2026), and so do the lists below. The tools and their versions are in requirements-<series>.txt, installed in the sandbox images.

  problem      breaks a rule OCA makes mandatory, or one of a few security rules of ruff (SECURITY). It fails Gate 2.
  suggestion   style that OCA's tools repair by themselves (line length, import order, newer syntax, XML layout). Never fails:
               nothing here rewrites a file, and making the agent do it by hand costs money and helps nobody. Also LATER.
  switched off a rule the code turns off by a comment. Naming the rule is allowed and always shown to the reviewer; turning off
               every rule at once is a problem.

Only what is new counts: a problem the module already had on the base branch is not the change's (base_path), so an old client
module can be extended without repairing all of it first.

It runs in the Gate 2 sandbox. The tools only read the code, but pylint puts the module's folder on its own Python path, so a
file in it could be started: never run this next to the runner's secrets. No setting of the module or the repository is read.
"""
import collections
import concurrent.futures
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tokenize

TOOLS = os.environ.get("LINT_TOOLS", "/opt/lint")
TIMEOUT = int(os.environ.get("LINT_TIMEOUT", "300"))

COMMON = """anomalous-backslash-in-string assignment-from-none attribute-deprecated dangerous-default-value deprecated-module
development-status-allowed duplicate-key eval-used manifest-author-string manifest-deprecated-key manifest-required-key
manifest-version-format method-compute method-inverse method-required-super method-search pointless-statement
pointless-string-statement print-used redundant-keyword-arg reimported return-in-init sql-injection too-few-format-args
translation-field translation-required unreachable use-vim-comment attribute-string-redundant consider-merging-classes-inherited
context-overridden except-pass invalid-commit manifest-maintainers-list missing-return odoo-addons-relative-import
renamed-field-parameter resource-not-exist test-folder-imported translation-contains-variable translation-positional-used
website-manifest-key-not-valid-uri external-request-timeout"""
# OCA's mandatory rules, without the ones about publishing at OCA itself: its name as author (manifest-required-author), its README
# (missing-readme), its categories (category-allowed), and its licences (license-allowed: the manifest check judges the licence).
# A manifest may have a "description": OCA puts that text in the README it asks for.
MANDATORY = {
    "16.0": COMMON,                              # and eight names that this version of pylint-odoo no longer knows
    "20.0": COMMON + """ bad-builtin-groupby deprecated-name-get deprecated-odoo-model-method deprecated-self-cr
        inheritable-method-lambda inheritable-method-string invalid-email manifest-behind-migrations manifest-data-duplicated
        missing-odoo-file no-raise-unlink no-search-all no-wizard-in-models prohibited-method-override prefer-env-translation
        translation-format-interpolation translation-format-truncated translation-fstring-interpolation translation-injection
        translation-not-lazy translation-too-few-args translation-too-many-args translation-unsupported-format no-write-in-compute
        manifest-summary-multiline""",
}
BROKEN = "fatal,astroid-error,parse-error,syntax-error"        # pylint could not read a file: never passed over in silence
DEPRECATED_MODULES = {"16.0": "pdb,pudb,ipdb,bs4", "20.0": "pdb,pudb,ipdb,bs4,pytz"}
PYTHON = {"16.0": "py39", "20.0": "py312"}                # the Python of the sandbox, and of the official Odoo image
# ruff, as OCA sets it: what does not compile, real mistakes (F: undefined and unused names, B: bugbear), too complex functions
RULES = ("E4", "E7", "E9", "F", "B", "C90")
# not OCA's: running text as code or as a shell command, unsafe loading, and no check of a server's certificate
SECURITY = ("S102", "S301", "S501", "S506", "S602", "S605")
TWICE = ("B006",)                                          # pylint says the same (dangerous-default-value)
STYLE = ("E501", "I", "UP", "W")
# Rules that OCA's older tools for a version do not apply to its own modules of that version: there only a suggestion
LATER = {"16.0": ("B023", "E741"), "20.0": ()}
RUFF_CONFIG = ("exclude = []", 'lint.per-file-ignores = {"__init__.py" = ["F401", "I001"], "__manifest__.py" = ["B018"]}', "lint.mccabe.max-complexity = 16",
               'lint.isort.section-order = ["future", "standard-library", "third-party", "odoo", "odoo-addons", "first-party", "local-folder"]',
               'lint.isort.sections = {"odoo" = ["odoo"], "odoo-addons" = ["odoo.addons"]}')
# odoo-pre-commit-hooks: the layout rules it repairs by itself, and OCA's README format
HOOKS_STYLE = {"xml-header-wrong", "xml-header-missing", "xml-tag-position", "xml-attributes-order", "po-pretty-format", "prefer-readme-rst",
               "weblate-component-too-long"}

START = {"pylint": "from pylint import run_pylint as main", "module": "from oca_pre_commit_hooks.cli import main",
         "po": "from oca_pre_commit_hooks.cli_po import main"}
Finding = collections.namedtuple("Finding", "kind path line rule text")      # kind: problem, suggestion, off


class LintFailed(Exception):
    """A tool did not run or gave no usable answer: that is never a passed lint."""


def run(tool, args, cwd, home):
    """Starts one tool. Returns its exit code and output. It sees neither the machine's Python packages nor any setting."""
    if tool == "ruff":
        cmd = [os.path.join(TOOLS, "bin", "ruff"), *args]
    else:
        cmd = [sys.executable, "-I", "-S", "-c", f"import sys; sys.path.insert(0, {TOOLS!r}); {START[tool]}; sys.exit(main())", *args]
    env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "LANG": "C.UTF-8", "PYLINTHOME": home, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise LintFailed(f"{tool} ran past {TIMEOUT} seconds")
    except OSError as e:
        raise LintFailed(f"{tool} is not installed here ({e.strerror})")
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def answer(tool, out, err):
    try:
        return json.loads(out)
    except ValueError:
        raise LintFailed(f"{tool} gave no result: {(err or out).strip()[-300:]}")


def files(root, module, *endings):
    return [os.path.relpath(os.path.join(folder, n), root) for folder, _, names in os.walk(os.path.join(root, module))
            for n in sorted(names) if n.endswith(endings)]


def pylint(root, module, series, home):
    # every file by name: from the module alone, pylint leaves out folders without __init__.py, such as migrations/
    code, out, err = run("pylint", [
        f"--rcfile={os.devnull}", "--load-plugins=pylint_odoo", "--persistent=n", "--score=n", "--jobs=1", "--output-format=json",
        "--ignore=", "--ignore-patterns=", "--disable=all", f"--enable={','.join(MANDATORY[series].split())},{BROKEN}", f"--valid-odoo-versions={series}",
        "--manifest-required-keys=license", "--manifest-deprecated-keys=active",
        f"--deprecated-modules={DEPRECATED_MODULES[series]}", module, *files(root, module, ".py")], root, home)
    if code & 32:
        raise LintFailed(f"pylint did not start: {err.strip()[-300:]}")
    for m in answer("pylint", out, err):
        yield Finding("problem", m["path"], m["line"], m["symbol"], m["message"].split(" - More info ")[0])


def ruff(root, module, series, home):
    config = [x for c in RUFF_CONFIG for x in ("--config", c)]
    code, out, err = run("ruff", [
        "check", "--isolated", "--no-respect-gitignore", "--no-cache", "--no-fix", "--output-format=json", "--exit-zero",
        f"--target-version={PYTHON[series]}", "--select", ",".join((*RULES, *SECURITY, *STYLE)), "--ignore", ",".join(TWICE), *config, module],
        root, home)
    for m in answer("ruff", out, err):
        rule = m["code"] or "syntax"
        style = rule.rstrip("0123456789") in STYLE or rule in STYLE or rule in LATER[series]
        yield Finding("suggestion" if style else "problem", os.path.relpath(m["filename"], os.path.realpath(root)),
                      m["location"]["row"], rule, m["message"])


def unknown_names(root, module, series):
    """Names in the module's tests/ that exist nowhere (ruff F821), as [(path in the module, text)]."""
    with tempfile.TemporaryDirectory(prefix="lint-") as home:
        code, out, err = run("ruff", ["check", "--isolated", "--no-respect-gitignore", "--no-cache", "--no-fix", "--output-format=json", "--exit-zero",
                                      f"--target-version={PYTHON[series]}", "--select", "F821", os.path.join(module, "tests")], root, home)
    where = lambda m: os.path.relpath(m["filename"], os.path.join(os.path.realpath(root), module))      # noqa: E731
    return [(where(m), f"{where(m)} line {m['location']['row']}: {m['message']}") for m in answer("ruff", out, err)]


# the two forms of odoo-pre-commit-hooks:  path:12: rule text   (0.2)     path:12 text - [rule]   (0.0)
HOOK_LINES = (re.compile(r"^(?P<path>[^:\n]+?)(?::(?P<line>\d+))?: (?P<rule>[a-z][a-z0-9]*(?:-[a-z0-9]+)+) (?P<text>.*)$"),
              re.compile(r"^(?P<path>[^:\n]+?)(?::(?P<line>\d+))? (?P<text>.*) - \[(?P<rule>[a-z][a-z0-9-]+)\]$"))


def hooks(tool, root, module, home, targets):
    # an empty settings file: without one, the tool takes .oca_hooks.cfg from the repository, which can switch rules off
    code, out, err = run(tool, [f"--config={os.devnull}", *targets], root, home)
    found = []
    for line in out.splitlines():
        m = next((m for m in (p.match(line) for p in HOOK_LINES) if m), None)
        if m:
            path, text = (x.replace(root[1:] + "/", "") for x in (m["path"], m["text"]))        # it names files from / on
            found.append(Finding("suggestion" if m["rule"] in HOOKS_STYLE else "problem", path.lstrip("/"), int(m["line"] or 1), m["rule"], text))
    if code not in (0, 1) or (code == 1 and not found) or (code == 0 and err.strip()):
        raise LintFailed(f"odoo-pre-commit-hooks gave no usable answer: {(err or out).strip()[-300:]}")
    return found


OFF = re.compile(r"\b(?:ruff\s*:\s*(?:disable|ignore|file-ignore)|pylint\s*:\s*(?:disable(?:-next|-msg|-all)?|skip-file)|noqa)\b"
                 r"(?:\s*[=:\[]\s*(?P<rules>\w[\w, -]*))?", re.I)
OFF_XML = re.compile(r"<!--\s*(?:oca-hooks|pylint)\s*:\s*disable\s*=\s*(?P<rules>[^>]*?)\s*-->", re.I)
# names that stand for many rules: every rule, a whole group of pylint's, all of pylint-odoo's; a letter alone also for ruff
MANY = {"", "all", "c", "e", "f", "i", "r", "w", "b", "s", "odoolint"}


def off(path, line, match):
    # only the first word of each part is a rule: the rest is the reason (noqa: S602 the command is fixed)
    names = [x.split()[0] for x in (match["rules"] or "").split(",") if x.strip()]
    if not names or MANY & {x.lower() for x in names}:
        return Finding("problem", path, line, "all-rules-off", "This comment turns off many rules at once: name the one rule it is about")
    return Finding("off", path, line, ", ".join(names), "switched off by a comment")


def switched_off(root, module):
    """The comments that turn a rule off. One that names no rule, or a whole group of them, is a problem."""
    for folder, _, names in os.walk(os.path.join(root, module)):
        for name in sorted(names):
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, root)
            if not name.endswith((".py", ".xml")):
                continue
            try:
                with open(path, "rb") as f:
                    source = f.read()
                if name.endswith(".xml"):
                    text = source.decode("utf-8", "replace")
                    comments = [(text.count("\n", 0, m.start()) + 1, m) for m in OFF_XML.finditer(text)]
                else:
                    comments = [(t.start[0], m) for t in tokenize.tokenize(io.BytesIO(source).readline)
                                if t.type == tokenize.COMMENT for m in OFF.finditer(t.string)]
            except (OSError, SyntaxError, tokenize.TokenError) as e:
                raise LintFailed(f"{rel} cannot be read: {e}")
            for line, m in comments:
                yield off(rel, line, m)


def lint(root, module, series):
    """Every finding in root/module, by file and line."""
    if series not in MANDATORY:
        raise LintFailed(f"there are no lint rules for Odoo {series}")
    root = os.path.realpath(root)
    po = files(root, module, ".po", ".pot")
    with tempfile.TemporaryDirectory(prefix="lint-") as home, concurrent.futures.ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(lambda f, *a: list(f(*a)), *job) for job in (
            (pylint, root, module, series, home), (ruff, root, module, series, home), (hooks, "module", root, module, home, [module]),
            *([(hooks, "po", root, module, home, po)] if po else []), (switched_off, root, module))]
        found = [f for job in jobs for f in job.result()]
    return sorted(set(found), key=lambda f: (f.path, f.line, f.rule))


def new_ones(now, before):
    """What is in now and was not there before, whatever line it is on."""
    key = lambda f: (f.kind, f.path, f.rule, re.sub(r"\d+", "#", f.text))      # noqa: E731
    old = collections.Counter(map(key, before))
    out = []
    for f in now:
        if old[key(f)]:
            old[key(f)] -= 1
        else:
            out.append(f)
    return out


def judge(root, module, series, base_root=""):
    """The lint of the change: {problems, suggestions, switched_off (lists of texts), older (a number)}. base_root holds the
    module as it is on the base branch, when it is there already."""
    now, before = lint(root, module, series), []
    if base_root and os.path.isdir(os.path.join(base_root, module)):
        try:
            before = lint(base_root, module, series)
        except LintFailed:                       # the old version cannot be judged: then everything counts
            pass
    new = new_ones(now, before)
    where = lambda f: f"{f.path[len(module) + 1:]} line {f.line}"                # noqa: E731
    text = lambda f: f"{where(f)}: {f.text.strip().rstrip('.')} ({f.rule})"      # noqa: E731
    return {"problems": [text(f) for f in new if f.kind == "problem"], "suggestions": [text(f) for f in new if f.kind == "suggestion"],
            "switched_off": [f"{f.rule} ({where(f)})" for f in new if f.kind == "off"],
            "older": sum(f.kind == "problem" for f in now) - sum(f.kind == "problem" for f in new)}


def versions():
    """The installed tools, for the self-test:  "pylint-odoo 10.0.11, ruff 0.16.8, ...". Raises LintFailed when one is missing."""
    try:
        names = os.listdir(TOOLS)
    except OSError:
        names = []
    out = []
    for tool in ("pylint_odoo", "ruff", "oca_odoo_pre_commit_hooks"):
        found = [n[len(tool) + 1:-len(".dist-info")] for n in names if n.startswith(tool + "-") and n.endswith(".dist-info")]
        if not found:
            raise LintFailed(f"{tool.replace('_', '-')} is not installed in {TOOLS}")
        out.append(f"{tool.replace('_', '-')} {found[0]}")
    return ", ".join(out)


if __name__ == "__main__":                       # by hand:  python3 lint.py <folder> <module> <series> [<folder of the base version>]
    print(json.dumps(judge(*sys.argv[1:5]), indent=1, ensure_ascii=False))
