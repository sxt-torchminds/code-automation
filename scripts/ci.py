"""
The checks that need no secret, no Claude, no n8n and no Odoo. GitHub runs them for every push and pull request
(.github/workflows), and anybody can run the same ones by hand. README.md, "Automatic checks", says what they cover.

    python scripts/ci.py workflows      the n8n workflows: generated from the script, every expression can be read (needs Node.js)
    python3 scripts/ci.py runner        the runner and Gate 2: every suite that needs no Odoo (Linux; on a laptop in the runner image)
    python3 scripts/ci.py install       what "runner" needs on a plain Ubuntu 24.04: Python packages, OCA's lint tools, the secret scanner

It never changes a file of the repository: it works on copies in a temporary folder. Python's standard library only.
"""
import concurrent.futures
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENV = os.path.expanduser("~/.cache/code-automation-ci/venv")
LINT, SCANNER = "/opt/lint", "/usr/local/bin/betterleaks"      # where the runner image has them, and where the code looks for them
ON_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"
SUITE_TIMEOUT = 420

# What each suite of runner/tests looks after, in words for whoever reads a red check. A new test_*.py runs by itself.
SUITES = {
    "test_gate2.py": "Gate 2 itself: which tests count for a criterion, the test-first proof, the copy the sandbox gets, git's limits",
    "test_conventions.py": "the conventions check (adapters/odoo/conventions.py): good and bad small modules, per Odoo version",
    "test_lint.py": "the lint of Gate 2 with OCA's rules (adapters/odoo/lint)",
    "test_regression.py": "what Gate 2 reads in a spec and a module before it tests an upgrade",
    "test_licences.py": "the warning about the licences of a module's dependencies",
    "test_glossary.py": "whether a client has a glossary, and that the starter's example rows never count as its words",
    "test_deployment.py": "what a person needs to bring a change to production, and what is filed below the as-built spec",
    "test_checklist.py": "the playbook checklist: every point a design has to settle has an answer",
    "test_system_map.py": "the map of what a client's system runs: only the client's own, and nothing but lookups",
    "test_traceability.py": "the table from requirement to criteria, tests and code",
    "test_secret_scan.py": "the secret scan before every push",
    "test_github_app.py": "the GitHub App: its tokens, and the signature of GitHub's messages",
    "test_memory.py": "what is written to a client's memory repository",
    "test_oca_pins.py": "the fixed commits of a client's OCA repositories",
    "test_run_record.py": "what the run record says about the runner's version and the agent's checks",
    "test_stop.py": "ending the stage of a stopped run, and results n8n does not take at once",
    "test_cleanup.py": "the removal of old workspaces",
    "test_stages.py": "the stages, with a scripted stand-in for Claude; also that every place knows the same categories",
}
# Only part of these can run without Odoo. The rest runs on a laptop with the stack (runner/README.md, Tests).
PART = {
    "test_regression.py": ["Rules"],
    "test_stages.py": [*(f"Stages.test_{n}" for n in (
        "9d_categories", "10_runner_oca_endpoints", "2c_the_runner_scans_what_it_pushes", "2d_no_scan_no_push", "2e_review_and_pull_request",
        "2f_lessons", "2g_the_next_run_finds_the_spec", "2h_what_a_deployment_needs",
        "4a_each_stage_costs_only_its_own_calls", "4b_every_promised_document_fits",
        "4d_lessons_carry_the_local_date", "5_refusals", "6_model_settings", "7b_a_commit_that_cannot_be_had", "9_oca_library",
        "9f_time_for_the_checks", "9i_the_table_in_the_pull_request", "9j_licences_at_gate1", "9k_licences_of_the_change",
        "9l_the_clients_glossary", "9m_the_module_name", "9p_the_playbook_checklist", "9q_the_points_of_the_real_playbooks", "9r_a_copied_draft_loses_the_old_tables",
        "9n_a_module_name_of_oca_or_enterprise", "9v_the_map_of_the_clients_system")),
        "TestFirst.test_h_an_interruption_does_not_repeat_the_tests_step",
        *(f"TokenEnds.test_{n}" for n in (
            "a_an_old_token_at_the_start", "b_steps_longer_than_a_tokens_life", "c_between_the_push_and_the_pull_request", "d_the_lessons",
            "e_between_two_tries", "f_no_new_token_can_be_had", "g_stopped_while_a_new_token_is_asked_for", "h_every_token_of_the_stage_is_a_secret"))],
}

problems = []


def problem(title, text, file=None):
    """One thing that is wrong, in plain words: in the log, on the run's page, and next to the file in a pull request."""
    problems.append((title, text))
    print(f"\nWRONG  {title}\n       " + text.replace("\n", "\n       "), flush=True)
    if ON_GITHUB:
        safe = lambda s: s.replace("%", "%25").replace("\r", "").replace("\n", "%0A")                                # noqa: E731
        print(f"::error {f'file={file},' if file else ''}title={safe(title).replace(':', '%3A').replace(',', '%2C')}::{safe(text)}", flush=True)


def finish():
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("".join(f"### Wrong: {t}\n\n```text\n{x.replace('```', chr(39) * 3)}\n```\n\n" for t, x in problems) or "Everything passed.\n")
    print(f"\n{len(problems)} problem(s)" if problems else "\nEverything passed")
    sys.exit(1 if problems else 0)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


# ---- the n8n workflows -------------------------------------------------------------------------------------------------

def python_files():
    return sorted(p for folder in ("adapters", "n8n", "runner", "scripts") for p in glob.glob(os.path.join(ROOT, folder, "**", "*.py"), recursive=True))


def check_python():
    """Every Python file can be read, also the ones that no suite here loads (n8n/deploy.py, the n8n suites, the long stage tests)."""
    for path in python_files():
        name = os.path.relpath(path, ROOT).replace(os.sep, "/")
        try:
            compile(read(path), name, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as e:
            problem(f"{name} is not valid Python", f"line {getattr(e, 'lineno', '?')}: {e}", name)
    print(f"{len(python_files())} Python files can be read")


def check_workflows():
    node = shutil.which("node")
    if not node:
        return problem("Node.js is missing", "This check needs the program node (https://nodejs.org).")
    with tempfile.TemporaryDirectory() as tmp:
        for folder in ("n8n", "contract"):
            shutil.copytree(os.path.join(ROOT, folder), os.path.join(tmp, folder), ignore=shutil.ignore_patterns("workflows", "__pycache__"))
        for target in ("laptop", "server"):
            os.makedirs(os.path.join(tmp, "n8n", "workflows", target))
        r = subprocess.run([sys.executable, os.path.join(tmp, "n8n", "build_workflows.py")], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode:
            return problem("n8n/build_workflows.py stops with an error", "It cannot write the workflows:\n" + r.stderr.strip()[-1500:], "n8n/build_workflows.py")
        names = lambda root: {os.path.relpath(p, root).replace(os.sep, "/") for t in ("laptop", "server") for p in glob.glob(os.path.join(root, t, "*.json"))}  # noqa: E731
        made, there = os.path.join(tmp, "n8n", "workflows"), os.path.join(ROOT, "n8n", "workflows")
        for name in sorted(names(made) | names(there)):
            file = f"n8n/workflows/{name}"
            if name not in names(made):
                problem(f"{file} is not made by the script", "n8n/build_workflows.py does not write this file. Delete it, or add the workflow to the script.", file)
            elif name not in names(there):
                problem(f"{file} is missing", "Run  python n8n/build_workflows.py  and commit the file it writes.")
            elif read(os.path.join(made, name)) != read(os.path.join(there, name)):
                problem(f"{file} is not what the script writes",
                        f"{difference(read(os.path.join(there, name)), read(os.path.join(made, name)))}\n"
                        "The workflow files are generated, never edited by hand: make the change in n8n/build_workflows.py, run\n"
                        "python n8n/build_workflows.py  and commit the script together with the files it writes.", file)
        print(f"{len(names(made))} workflow files compared with what n8n/build_workflows.py writes")
        for name in sorted(names(made)):                       # one after another, so that the message names the file
            r = subprocess.run([node, os.path.join(ROOT, "n8n", "check_expressions.js")], input=f"[{read(os.path.join(made, name))}]", capture_output=True, text=True, encoding="utf-8", errors="replace")
            if r.returncode:
                problem(f"n8n could not read an expression or a Code node of {name}",
                        "It would only fail when a run gets there. Workflow | node | place | error:\n" + (r.stdout + r.stderr).strip()[:2500], "n8n/build_workflows.py")
            print(f"  {name}: {r.stdout.strip().splitlines()[-1] if r.stdout.strip() else 'no answer'}")
    r = subprocess.run([node, os.path.join(ROOT, "n8n", "tests", "test_markdown.js")], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode:
        problem("The Markdown of emails, pages and reports is shown wrongly", "node n8n/tests/test_markdown.js  fails (the code is n8n/markdown.js):\n"
                + failed_js(r.stdout + r.stderr), "n8n/markdown.js")
    print("n8n/markdown.js: " + ("passed" if not r.returncode else "failed"))


def difference(old, new):
    """The first place where a workflow file is not what the script writes: the node's name, or the line."""
    try:
        mine, right = ({n["name"]: n for n in json.loads(t)["nodes"]} for t in (old, new))
    except (ValueError, KeyError, TypeError):
        return "The file is no workflow that can be read."
    names = [n for n in {**mine, **right} if mine.get(n) != right.get(n)]
    return f"Different node(s): {', '.join(names[:5])}{' ...' if len(names) > 5 else ''}." if names else "The nodes are the same; the connections or settings differ."


def failed_js(out):
    names = re.findall(r"^\s*not ok \d+ - (.*)$|^\s*✖ (.*)$", out, re.M)
    return "\n".join(dict.fromkeys(f"- {a or b}" for a, b in names))[:1500] or out.strip()[-1500:]


# ---- the runner and Gate 2 ----------------------------------------------------------------------------------------------

def dockerfile():
    return read(os.path.join(ROOT, "runner", "Dockerfile")).replace("\\\n", " ").splitlines()


def runner_folder(target):
    """The /runner folder of the image, made from the COPY lines of runner/Dockerfile: a file that is missing there is missing here too."""
    for line in dockerfile():
        words = line.split()
        if line.startswith("COPY ") and "--from" not in line and words[-1].startswith("/runner/"):
            to = os.path.join(target, words[-1][len("/runner/"):])
            os.makedirs(to, exist_ok=True)
            for name in (w for w in words[1:-1] if not w.startswith("--")):
                source = os.path.join(ROOT, name)
                if os.path.isdir(source):
                    shutil.copytree(source, to, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
                elif os.path.isfile(source):
                    shutil.copy(source, to)
                else:
                    problem(f"{name} is missing", "runner/Dockerfile copies this file into the image, but it is not in the repository. Was it renamed? Then change the COPY line too.", "runner/Dockerfile")
    shutil.copy(os.path.join(ROOT, "runner", "git_guard.py"), target)          # /usr/local/bin/git in the image


def jobs():
    """[(name, file, tests)]: one process each. The stage tests are shared out over three, as they take longest."""
    out = []
    for path in sorted(glob.glob(os.path.join(ROOT, "runner", "tests", "test_*.py"))):
        name = os.path.basename(path)
        tests = PART.get(name, [])
        parts = 3 if len(tests) > 3 else 1
        out += [(name + (f" ({i + 1} of {parts})" if parts > 1 else ""), path, tests[i::parts]) for i in range(parts)]
    order = ["test_stages.py", "test_lint.py", "test_stop.py", "test_gate2.py"]                                     # the long ones first
    return sorted(out, key=lambda j: next((i for i, o in enumerate(order) if j[0].startswith(o)), 9))


def surroundings(runner, tmp):
    """(an empty home folder, the environment of a suite): no setting or key of this computer reaches it."""
    home = tempfile.mkdtemp(dir=tmp)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ")}
    env |= {"HOME": home, "TMPDIR": home, "RUNNER_DIR": runner, "CONTRACT_DIR": os.path.join(runner, "contract"), "ODOO_SOURCE": os.path.join(tmp, "odoo"), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
    if sys.prefix != sys.base_prefix:                           # the packages of "install": the sandbox server starts "python3"
        env["PATH"] = os.path.join(sys.prefix, "bin") + os.pathsep + env["PATH"]
    return home, env


def loads(runner, tmp):
    """Whether the runner's own files can be loaded at all. If not, every suite would fail with the same words: said once here."""
    home, env = surroundings(runner, tmp)
    env |= {"WORK_DIR": home, "JOBS_DIR": os.path.join(home, "jobs"), "REFS_DIR": home}
    r = subprocess.run([sys.executable, "-c", "import app, check_server, refs_sync"], cwd=runner, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if r.returncode:
        problem("The runner cannot be loaded", r.stderr.strip()[-1200:] + ("\nA file of runner/ that another one imports must also be in the COPY lines of runner/Dockerfile."
                if "No module named" in r.stderr else "") + "\nNo suite was run, as all of them need it.", "runner/Dockerfile" if "No module named" in r.stderr else None)
    return not r.returncode


def run_suite(job, runner, tmp):
    name, path, tests = job
    home, env = surroundings(runner, tmp)
    start = time.time()
    try:
        r = subprocess.run([sys.executable, path, *tests], cwd=home, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=SUITE_TIMEOUT)
        code, out = r.returncode, r.stdout + r.stderr
    except subprocess.TimeoutExpired as e:
        code, out = None, "".join(x.decode(errors="replace") if isinstance(x, bytes) else x or "" for x in (e.stdout, e.stderr))
    return name, code, out, time.time() - start


def reasons(out):
    """What failed, from the output of unittest: the test, what it is about, and the last line of its error."""
    found = []
    for block in re.split(r"^={70}$", out, flags=re.M)[1:]:
        head, _, trace = block.strip().partition("\n" + "-" * 70)
        trace = re.split(r"^-{70}$", trace, flags=re.M)[0].strip().splitlines()
        last = next((i for i in range(len(trace) - 1, -1, -1) if re.match(r"[A-Za-z_][\w.]*(Error|Exception|Interrupt|Exit|Expired|Fail)?\b.*", trace[i]) and not trace[i].startswith(" ")), 0) if trace else 0
        why = next((i for i, t in enumerate(trace) if re.match(r"[\w.]*(Error|Exception|Expired)\b", t)), last)
        found.append("- " + " ".join(x.strip() for x in head.splitlines())[:300] + ("\n  " + "\n  ".join(trace[why:why + 6])[:700] if trace else ""))
    return "\n".join(dict.fromkeys(found))[:3500] or out.strip()[-1500:] or "It ended without a word."


def check_runner():
    if not sys.platform.startswith("linux"):
        sys.exit("The runner's suites need Linux. On a laptop, run them in the runner image: see README.md, Automatic checks.")
    python = os.path.join(VENV, "bin", "python3")               # made by "install"; the runner image has the packages already
    if os.path.exists(python) and os.path.realpath(sys.prefix) != os.path.realpath(VENV):
        os.execv(python, [python, os.path.abspath(__file__), "runner"])
    missing = [what for what, there in (("the secret scanner betterleaks", os.path.isfile(SCANNER)), ("OCA's lint tools", os.path.isdir(os.path.join(LINT, "pylint"))),
                                        ("git", shutil.which("git"))) if not there]
    if missing:
        sys.exit(f"Missing: {', '.join(missing)}. Run  python3 scripts/ci.py install  first, or use the runner image (README.md, Automatic checks).")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        runner = os.path.join(tmp, "image", "runner")
        os.makedirs(runner)
        os.makedirs(os.path.join(tmp, "odoo", "addons"))        # the stages look whether Odoo's source is there; no test here reads it
        runner_folder(runner)
        if problems or not loads(runner, tmp):
            return
        with concurrent.futures.ThreadPoolExecutor(max(2, min(4, len(os.sched_getaffinity(0))))) as pool:
            for name, code, out, seconds in pool.map(lambda j: run_suite(j, runner, tmp), jobs()):
                ran = re.search(r"^Ran (\d+) tests?", out, re.M)
                skipped = re.search(r"skipped=(\d+)", out)
                fine = code == 0 and ran and int(ran[1])
                print(f"{'PASS' if fine else 'FAIL'}  {name:<28} {seconds:4.0f} s  {ran[1] if ran else 0} tests" + (f", {skipped[1]} skipped" if skipped else ""), flush=True)
                if fine:
                    continue
                file = name.split(" ")[0]
                text = f"This suite looks after {SUITES.get(file, 'a part of the runner')}.\n"
                if code is None:
                    text += f"It did not end within {SUITE_TIMEOUT // 60} minutes. Its last lines:\n{out.strip()[-1000:]}"
                elif code == 0:
                    text += "It ended without running a test."
                else:
                    text += reasons(out)
                if "No module named" in text:
                    text += "\nA test that needs Odoo or a package that is not in scripts/ci-requirements.txt cannot run here: name in PART in scripts/ci.py what can."
                problem(f"{file} fails", text, f"runner/tests/{file}")
                if ON_GITHUB:
                    print(f"::group::The whole output of {name}\n{out.strip()}\n::endgroup::", flush=True)


def install():
    """On a plain Ubuntu 24.04, whose Python (3.12) is the one of the runner image. Every package is pinned with its checksum; the secret
    scanner is the one of the runner image, from the same line of runner/Dockerfile."""
    run = lambda *argv: subprocess.run(argv, check=True)                                                                  # noqa: E731
    run(sys.executable, "-m", "venv", VENV)
    pip = [os.path.join(VENV, "bin", "pip"), "install", "--quiet", "--disable-pip-version-check", "--no-deps", "--require-hashes"]
    run(*pip, "--only-binary", ":all:", "-r", os.path.join(ROOT, "scripts", "ci-requirements.txt"))
    if not os.path.isdir(LINT):
        run("sudo", "install", "-d", "-o", str(os.getuid()), LINT)
    run(*pip, "--target", LINT, "--upgrade", "-r", os.path.join(ROOT, "adapters", "odoo", "lint", "requirements-20.0.txt"))
    image = next(line.split()[1] for line in dockerfile() if re.fullmatch(r"FROM \S+@sha256:\w{64} AS betterleaks", line))
    box = subprocess.run(["docker", "create", image], check=True, stdout=subprocess.PIPE, text=True).stdout.strip()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            run("docker", "cp", f"{box}:/usr/bin/betterleaks", tmp)
            run("sudo", "install", "-m", "755", os.path.join(tmp, "betterleaks"), SCANNER)
    finally:
        subprocess.run(["docker", "rm", box], check=True, stdout=subprocess.DEVNULL)
    run(SCANNER, "--version")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    what = sys.argv[1] if len(sys.argv) == 2 else ""
    if what == "install":
        install()
    elif what == "workflows":
        check_python()
        check_workflows()
        finish()
    elif what == "runner":
        check_runner()
        finish()
    else:
        sys.exit(__doc__)
