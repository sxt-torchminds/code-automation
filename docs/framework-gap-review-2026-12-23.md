# Framework gap review, 23 December 2026

Compares three things: the framework (15 Dec 2026), the document "CA workflows explained" (23 Dec 2026, called "the
document" below) and this repository at commit `4040612`.

**Assumed finished:** the category playbooks (skills) and the knowledge graph, which teammates are building. Only the way
they plug into this repository is reviewed.

**How it was checked.** Read: both documents, the runner, Gate 2, prompts, contract, compose files, and the generator of all six
workflows. Findings marked *Tested* were reproduced on throwaway copies or in a throwaway container of the runner image. The others
come from reading the code. No live run was made, the server was not looked at, and no code or running service was changed.

## Result

The design is sound and is better than the framework in several places (section 5). Improvements are needed, mostly in
the runner and Gate 2, with a few in the n8n state machine.

| The document's 14 improvements | Count | Which |
|---|---|---|
| Needed now | 4 | 1 lint, 2 secret scan, 4 prove test-first, 5 Gate 2 failure to a person |
| Needed, but smaller than the document says | 3 | 6 glossary, 7 licences, 10 as-built |
| Needed later | 2 | 9 golden set and metrics, 12 memory hygiene |
| Teammates' work; only the connection is yours | 2 | 3 playbooks, 8 knowledge graph |
| Do not do now | 3 | 11 pilot scope (contradicts the framework), 13 create repositories, 14 automatic UAT |

The document also missed 13 points (section 2). Four of them matter more than most of its own list.

**Update, 2026-12-23:** A, B and C (see "Fixed" under each) and improvements 2, the secret scan, and 5, the decision after a failed Gate 2
(section 3), are fixed and tested on the laptop.

**Update, 2026-12-24:** D and E are fixed too, with the two findings of the live test (`docs/test-report-2026-12-24.md`):
the review and the retro now get the change requests of Gates 3 and 4, and Gate 3 shows the checks of the final commit. Improvement 1, the OCA lint, is built and
tested on the laptop (section 3). So is improvement 4: the runner proves that the tests fail before the code is written. A run stopped by hand in n8n,
which the live test showed to end without an email or a report, now gets both, and its stage at work is ended (`n8n/README.md`, Stopping a run
by hand); tested on the laptop with simulated runs and a scripted stand-in for Claude. The category Form can now be chosen, suggested by the agent
and confirmed at Gate 1, and the agent gets its guide (`playbooks/README.md`, The categories). A live run with a printed form passed.

**Update, 2026-12-25:** G is built and tested on the laptop: Gate 2 upgrades main's version with data in it, tests the client's dependent modules, and
runs the standard tests the spec names. J is built and tested on the laptop too: the run record names the code that worked on a run and how often the
agent ran the checks. The first Git tag is `v1.0.0`. M is built and tested on the laptop too: every OCA repository of a client is fixed at one commit. H is built and tested on the laptop: the as-built spec is
kept in the client's memory. The rest is open.

**Update, 2026-12-26:** I is built and tested on the laptop: a table follows every requirement to its criteria, tests and code. K is built: GitHub runs the
tests that need no Odoo and no secret for every push and pull request. 7 is built and tested on the laptop: a warning when the module's licence may not fit
one of its dependencies. 6 is built and tested on the laptop: people hear when a client has no glossary. 10 is built and
tested on the laptop: the release notes and what a deployment needs are kept with the as-built spec.

**Update, 2026-12-27:** a live run with the real Claude (Odoo 16.0) went through every gate and used G, M, H, I, 7, 6 and 10. It showed one fault, now corrected (under G).
The tests showed another: a stage that ended within a second or two could be faster than n8n, which was not waiting yet and refused the result. The runner gave
up, so the run waited for its whole time limit. The runner now sends such a result again (`runner/README.md`, Safety nets).
Two additions that are not in the lists below are built and tested on the laptop: W, the n8n tests wait for the real state of a run instead of for a time
(`n8n/README.md`, Testing), and N, an optional module name on the start form (`n8n/README.md`, Intake API). N was not tried with the real Claude. A later idea: a
prefix for module names per client.

**Update, 2026-12-28:** the categories Workflow, Interface and Conversion are added in the same way as Form, each with a first version of its guide. The teammates'
skills for them are not there yet, so a person still has to review the guides (`playbooks/README.md`, The categories).

## 1. The order I recommend

| Step | What | Size | Why here |
|---|---|---|---|
| 1 | A. Close the path from the Gate 2 sandbox to the runner's secrets | Medium | The most serious finding |
| 2 | B. Correct the acceptance-criteria check | Very small | Gate 2 can pass with a criterion untested |
| 3 | C. Tie Gate 3 to the checked commit and to an approving reviewer | Small to medium | The only second person in the process is not enforced |
| 4 | 2. Secret scan, before the push | Small | A secret on GitHub cannot be taken back |
| 5 | 5. Gate 2 failure opens a gate | Small | A failed build now throws away the approved spec and the money spent |
| 6 | F. Prepare the playbook and graph connection | Small to medium | Otherwise the teammates' files are partly ignored |
| 7 | 1. OCA lint with pylint-odoo | Medium | Done 2026-12-24. Agree who owns the adapter |
| 8 | D and E. UAT repair after a squash merge; cleanup while running | Small | Before the first real client |
| 9 | 4. Prove test-first | Medium | Done 2026-12-24. Changes how the build stage works |
| 10 | G to M, then 6, 7, 10 | Small each, G medium | During the pilot |
| 11 | 9. Golden set | Medium | After the playbooks land, before the first prompt or model change |

## 2. What the document missed

### A. High: code run in the Gate 2 sandbox can reach the runner's secrets. *Tested*

- **Now:** both sandboxes mount the whole work volume with write access (`docker-compose.yml:99` and `:134`). Installing a module
  runs code the agent wrote, and third-party OCA code. That code can:
  - read and change every other run's workspace, so other clients' code, specs and memory, and the runner's job files (`/work/jobs`);
  - write to `repo/.git/config` of a run. Git settings can name a program to start. The runner then runs `git status` on that
    folder and starts the program itself, as the user that can read the Claude credential and the GitHub App key.
- **Proof:** in the runner image, with the runner's own protection (`core.hooksPath=/dev/null`, `runner/stages.py:336`) switched on, a
  harmless program named in `.git/config` ran. In the live sandbox, `/work/jobs` and several runs' `.git/config` are writable.
- **Risk:** it needs harmful code in a module, an OCA repository, or a spec that misleads the agent. Nothing suggests it has happened.
- **Against:** "Isolation by client", and this repository's own rule that the sandbox holds nothing code could misuse.
- **Fix:** give the sandbox a copy of one run's module, dependencies and spec, without `.git`, and no access to `/work`. Return the log over HTTP.
  Do the Git-based check (`outside_module`) in the runner. Mounting `/work` read-only is a good first step: it stops the secrets path, but not the
  reading of other clients' files. Switching off single Git settings is not enough, because many can start programs.
- **Fixed:** the sandboxes get a copy over HTTP and no longer mount the work volume. They check one build at a time, on a
  read-only file system, and end every process and empty every folder afterwards. The self-test fails if a sandbox is not isolated.
  The runner writes a clone's Git settings anew before it uses it.
- **Found while fixing, and fixed too:** the agent itself had a similar path. `git log --output=<file>` counts as a read-only
  command for Claude Code, but writes a file anywhere. The image's `git` now refuses such options (`runner/git_guard.py`).
- **What remains, smaller:** both sandboxes use one throwaway test database server, and the code under test is an administrator of it.
  Harmful code could stay in that server and read or disturb a later check. It cannot reach a secret, a run's workspace, GitHub or the
  internet from there. A restricted database user, or one database server per check, would close it.

### B. High: Gate 2 can pass although a criterion has no test. *Tested*

- **Now:** `ac_check` (`adapters/odoo/check.py:475`) searches for the text of the ID anywhere in the test files.
  - With AC-1 to AC-10 and no test for AC-1, it reports "AC-1 to AC-10 each have a test", because "AC-1" is found inside "AC-10".
  - A comment such as `# AC-1 todo`, with no test at all, also passes.
- **Fix:** read the test files as Python, collect only `test_...` functions and their docstrings, and match whole numbers. Better still,
  compare with the tests that really ran: the check already lists them. Add both cases to the runner tests.
- The document marks this requirement as met.
- **Fixed:** exactly so, including the comparison with the tests that ran: a skipped test, or one in a file that `tests/__init__.py`
  does not import, does not count.

### C. High: Gate 3 does not check who reviewed, or what was merged

- **Now:** any merge of the run's pull request counts as Gate 3 passed (`n8n/build_workflows.py:2340`).
  - "A developer other than the requester" is only a sentence in the email. Nothing requires an approving review.
  - The merged commit is not compared with the commit Gate 2 checked. Someone can push to the run branch after the checks and merge it.
- **Why it matters more here:** the submitter decides every other gate (your decision), so Gate 3 is the only second pair of eyes. The
  repositories are also on GitHub Free, where the main branch of a private repository cannot be locked.
- **Fix, in the runner's `/github/pr-status` and in CA – GitHub events:**
  - read the pull request's last commit and its approving reviews;
  - compare the commit with the one Gate 2 passed. For this the review stage's final commit must be used: `ca_runs.commit` holds the build's;
  - if they differ, or there is no approval, record it and alert the admins instead of silently continuing.
- **Later:** a paid GitHub organisation with branch protection, which prevents it instead of only reporting it.
- **Fixed:** every merge is checked this way, whether the webhook, the 10-minute check or Check GitHub now finds it. A merge that
  fails the check is in the run's record and log, on the Gate 4 page, and in an email to the admins.
- **What remains:** whether the reviewer is the submitter cannot be checked, because GitHub knows logins and the run knows email
  addresses. The names are recorded. A GitHub login per person, for example in the client register, would close this.

### D. Medium: a repair after failed UAT conflicts when the pull request was squash-merged. *Tested*

- **Now:** "UAT failed" sends the run back to build on the same branch. After a squash merge that branch does not contain main's new
  commit. The next pull request then has an add/add conflict, which nobody in the run can solve. A normal merge works.
- **Fix:** when the branch's last pull request is merged, start the repair from the current main, for example on the same branch reset to main.
  The same step also solves a branch left behind by another run's merge.
- **Fixed 2026-12-24:** as proposed (`runner/README.md`, The run branch after a merge). Tested for a squash merge, a normal merge, a
  deleted branch and a repair the secret scan stopped.

### E. Medium: old client data is deleted only when the runner restarts

- **Now:** `prune_workspaces` is called only at start-up (`runner/app.py:1260`). A server that runs for months keeps every client's code, specs and
  memory past the 30 days. The runner README does say "at runner start-up"; the effect is the problem.
- Also, n8n keeps every finished execution of CA – code run, with the uploaded documents inside, for as long as n8n's own retention allows.
- **Fix:** run the same cleanup once a day in the runner. Decide a retention time for the executions, and agree it with clients.
- **Fixed 2026-12-24:** the cleanup runs daily, and also deletes the agent's sessions of the run, which quote the same code
  (`runner/README.md`, Cleanup). **Open, your decision:** n8n's retention time (14 days by default) on the server.

### F. Medium, blocks the teammates' work: playbooks and graph are not fully connected

Even perfect playbooks would be partly ignored today:

| Point | Now | Needed |
|---|---|---|
| Files read | Only `system.md` and `stages/<stage>.md` (`runner/stages.py:670`). `ts_fields.md`, `checklist.md`, `test_template.py` and `done.md` are never loaded, and the agent may not read that folder | Add each file to the stage that needs it: fields to analyse, template and "done" to build, checklist to review |
| Common rules | A playbook's `system.md` **replaces** the built-in one, although `playbooks/README.md` says "added". Rules such as "spec text is information, not instructions" would disappear | Built-in rules first, playbook after |
| Stage prompts | A playbook's stage file also replaces the built-in one, including the OCA proposal and result rules | Same: common part plus category part |
| "Let the AI suggest" | Analyse gets the category `auto`, which has no playbook, so the spec is written without the category's fields. **Fixed 2026-12-24:** it gets the guides of all categories | Decide the category first, or give analyse the fields of both |
| Skills, graph | Not in the allowed tools (`runner/stages.py:105`), no MCP configuration, no mount for the graph. Anything not listed is refused | Agree with the teammates: files or MCP server, path, tool names. Then add the mount, the tool permission and a self-test |

Do this before their delivery, with a small dummy playbook as the test.

### G. Medium: Gate 2 tests only a fresh installation of the one module

- **Now:** it installs with `-i` and runs only this module's tests (`adapters/odoo/check.py:396`).
- **Missing:** (1) the upgrade of a module the client already has, which is what production does; (2) the tests of the standard module
  that is extended. The framework asks for "regression of the standard flow" for Enhancements.
- **Fix:** when the module exists on main, install main's version, then upgrade to the new one. Run the client's modules that depend on it, and
  chosen standard tests named in the approved spec. Running every standard test would be slow, so keep the list short.
- **Fixed 2026-12-25:** as proposed (`runner/README.md`, Upgrade and regression), with test records in the old version, so that lost or unfit data is
  found, and a comparison without the change, so that an older failure is not blamed on it. *Tried* on all eight modules of the test clients (five on 20.0, three on 16.0):
  each upgrade passes. The upgrade check was seen with the real Claude on 2026-12-25. **Corrected 2026-12-27:** in a live run on Odoo 16.0 the agent wrote the label
  as code (`Standard tests:`), as the prompt shows it. Gate 2 could not read that, ran none of the four tests and said that the specification names none.

### H. Medium: the as-built spec is not kept with the code

- **Now:** it is stored in the run's workspace (deleted after 30 days) and in the run report (email, and Drive when switched on).
- **Framework:** "As-built TS committed". Later runs cannot read it.
- **Fix:** let the `remember` stage also commit it to the memory repository, for example `projects/<project>/specs/<run>.md`. Today that stage
  runs only when a lesson is kept, so it must then run every time.
- **Fixed 2026-12-25** (`runner/README.md`, As-built specs): `remember` files every as-built spec in the client's memory repository, also when no
  lesson is kept, and `projects/specs.md` lists them, so a later run opens only the ones about its module. Two runs that push at once lose nothing. A
  push that fails is shown to the person, and the run report still has the lessons and the spec. Not covered: the specs of runs that ended before
  this date, or that are stopped in n8n before this step, are not added, and the spec is not in the client's code repository. Not yet seen with the real Claude or on a real client's memory.

### I. Small: no link from requirement to test

The framework asks that every change traces back to a requirement ID, with a table of requirement, test and code. The prompts never
mention requirement IDs. Add the table to the spec draft (FS-xx to AC-n) and complete it in the review for the pull request.
- **Fixed 2026-12-25** (`runner/README.md`, From requirement to test): the draft ends with a table from every requirement (the document's own ID, otherwise FS-01 …) to its
  criteria. The runner checks it both ways, and Gate 1 lists each requirement that is not covered, or only in part, with the reason. For the pull request and the run
  report the runner adds the tests from its own proof and the code the reviewer names, if it is there. Not covered: nobody but the person at Gate 1 checks that
  the list is complete, and the table is not in the report of a run stopped in n8n. Not yet seen with the real Claude.

### J. Small: the run record cannot support the metrics yet

- The runner sends `runner_version` with every result, but `ca_runs` has no column for it. Results before and after a prompt change cannot be compared.
- How often the agent ran Gate 2 inside the build is not counted, so "build attempts to green" is unknown. The document says the data is collected.
- The README says the server always runs a tagged version, but this repository has no Git tag.
- **Fix now, even though the golden set comes later:** two columns, a counter, and the first tag. Data not recorded today cannot be recovered.
- **Fixed 2026-12-25, except the tag** (`runner/README.md`, Which code ran): `ca_runs` has `runner_versions`, `build_checks` and `build_checks_each`. The version is the
  Git commit in the image, with a fingerprint of changes not committed, because `FRAMEWORK_VERSION` is `dev` for all of them. The sandbox counts the checks.

### K. Small: no automatic tests for this repository

The test suites are good, but are started by hand. Add GitHub Actions for the parts that need no secrets: the Gate 2 script's own tests,
the GitHub App tests, the Markdown test, and "the generated workflows match `build_workflows.py`".
- **Fixed 2026-12-26** (`README.md`, Automatic checks): two GitHub Actions workflows run `scripts/ci.py` for every push and pull request: all runner suites that need
  no Odoo, 17 of the 60 stage tests (with the check that the categories agree everywhere), the generated workflows and their expressions. The same
  command runs on a laptop. Not covered: whatever needs Odoo, n8n or the real Claude, and the lint on Odoo 16.0's older Python. A red check cannot block a
  merge on GitHub Free with private repositories.

### L. Check before go-live: the Claude credential

- This laptop uses a subscription token. The framework requires an API key under commercial terms.
- With an API key the runner also adds `--bare` (`runner/stages.py:220`), so the server would run Claude in a way these tests never used.
  Make one full live test with an API key first. The server's credential was not checked.

### M. Medium, already in your own notes: OCA versions are not fixed

`docs/oca-version-gaps.md` describes it: the library can move between analyse and build, and may differ from production. The solution
there (a fixed commit per client repository) is right. Do it before the first client with OCA modules.
- **Fixed 2026-12-25** (`runner/README.md`, Fixed commits): every OCA repository of a client is fixed at a commit, the current one or production's. Every
  stage of a run reads, installs and names it. Only the admin action "Update OCA versions" moves it, logged and emailed. *Tried* with real OCA
  repositories on GitHub. A client without commits gets them at the next weekly sync; its runs are fixed at analyse until then. Not
  covered: Odoo itself and Odoo Enterprise are not fixed to a commit, the commits are not read from the client's own repository, and Python
  packages (problem 3) are still only reported. Not yet seen with the real Claude.

**Minor points to know:** answered questions do not count as rounds, so only the cost limit ends an endless question loop. The cost limit is
USD 350, while the two live runs cost about USD 2 each, so it will not notice a run that costs fifty times the usual.

## 3. The document's 14 improvements

| # | Improvement | Verdict | What to know |
|---|---|---|---|
| 1 | OCA lint with pylint-odoo | **Needed** | *Tested:* the current lint accepts an SQL injection and an undefined name. It is medium, not small: the sandbox has no internet, so the hooks must be built into the image; the 16.0 sandbox has no pre-commit and an old Python (3.9). `pre-commit` is installed in the runner image but never used. Check only the module's folder, and do not let formatters rewrite files. **Fixed 2026-12-24:** OCA's tools and mandatory rules of each version run in both sandboxes, on the module only, without rewriting anything; only problems the change adds count. *Measured* on 199 modules (190 of OCA, 9 built here): 6 have a problem, each a real one. `pre-commit` is out of the image: it only starts the same tools, and downloads them |
| 2 | Secret scan | **Needed** | The document's place is too late. The runner pushes the branch even when Gate 2 fails (`runner/stages.py:968`), so a secret would already be on GitHub. Scan before the push, and do not push when something is found. **Fixed 2026-12-23:** every push, pull request text and lesson is scanned first (`runner/README.md`, Secret scan) |
| 3 | Category playbooks | Teammates | See F for your part |
| 4 | Prove test-first | **Needed** | The prompt asks for it, nothing checks it. Suggested: the agent writes the tests, the runner runs them and records that each AC test fails, commits them, and the same session then writes the code. List later changes to the tests in the pull request. **Fixed 2026-12-24:** as suggested, and for the change requests of Gates 3 and 4 too (`runner/README.md`, Tests first). A test must fail for the right reason; a proven test that changes later is proved again; without a proof the build does not pass. *Found while fixing, and fixed too:* tests of an earlier run on the same module counted for the criteria of a new spec, as both are named AC-1, AC-2; and a test class whose shared preparation (`setUpClass`) failed was not counted, so Gate 2 said "1 of 1 passed". Not yet seen with the real Claude |
| 5 | Gate 2 failure to a person | **Needed** | The framework contradicts itself: the flow table says "to a human", the version 1 steps say "stops the run". Your design follows the second. The first is better. The build session can already be continued, so a gate "try again with a note, or stop" is small. **Fixed 2026-12-23:** a failed check opens that gate for the submitter, with at most two more builds per round (`n8n/README.md`, A failed Gate 2) |
| 6 | Glossary and domain model | Smaller | The agent already reads the whole client memory. Needed: a starter `client/glossary.md` for each new client, and one prompt line to use its terms. The domain model belongs in the teammates' `ts_fields.md`. **Both were done by 2026-12-24** (teammates, `864ef40`: the starter in `templates/memory/`, `rules/domain.md`, the prompts of analyse, review and retro). What was still missing: nobody noticed a client without one, and the starter's example rows could pass for real words. **Fixed 2026-12-26** (`runner/README.md`, The client's glossary): the "Client added" email and the first Gate 1 of a run say it, with the steps and the starter; the example rows never reach the agent. Not covered: whether the words are right or enough |
| 7 | Licence decision | Smaller | Partly there: the pull request marks AGPL modules with "check the licence terms", and Gates 1 and 3 show licences. Missing: a warning when an LGPL or proprietary module depends on an AGPL one. **Fixed 2026-12-26** (`runner/README.md`, Licence warning): found in the manifests, also through other modules, and shown at Gate 1, in the pull request, at Gate 3 and in the report; it stops nothing. Gate 2 also refused two correct licence names of Odoo ("GPL-3 or any later version", the same for GPL-2): corrected. Not covered: whether the software is passed on at all, and the client's other modules that depend on the changed one |
| 8 | Knowledge graph, Odoo documentation | Teammates | See F. The Odoo documentation is optional: the agent reads the source, which is more exact |
| 9 | Golden set and metrics | Later | Needs the playbooks first. Do J now |
| 10 | As-built extras | Smaller | Release notes already exist (retro prompt, closing email, report). The diagram comes from the teammates' graph. The real gap is H (fixed 2026-12-25). **What was still missing, fixed 2026-12-26** (`runner/README.md`, Deployment): the memory kept the spec without the release notes, and nobody was told in one place what a deployment takes. The runner now reads the version, install or upgrade, new Python packages and new user groups from the merged module; the run report shows them with the release notes, and both are filed below the spec. Not covered: the deployment itself, and a diagram. Not yet seen with the real Claude |
| 11 | Pilot on Odoo 20 only, 16 later | **Do not follow** | The framework says the opposite: version 1 is "Odoo 16 Community only", Odoo 20 by week 8. You support both, so choose by the real pilot client. Starting with one client and two categories is still right |
| 12 | Memory review dates | Later | Useful after some months of lessons |
| 13 | Create repositories from the form | **Do not do** | It needs the "Administration: write" permission for the App, a large new right for a task done once per client. Use a GitHub template repository and a short checklist |
| 14 | Automatic deployment and UAT | Not now | The framework keeps this manual in version 1. Automatic tests may prepare UAT, but a person or the client must still accept |

## 4. The 27 requirements, checked again

| Requirement | Document | My verdict | Reason when different |
|---|---|---|---|
| Spec-driven | Met | Partial | Met since the fix of 2026-12-25 (I) |
| Test-driven | Partial | Partial | Met since the fix of 2026-12-24 (4) |
| Domain-driven | Partial | Partial | Closer than described (6) |
| Humans decide, bots check | Met | Met | One person decides four gates, by your choice |
| Swappable agent | Met | Met | |
| Isolation by client | Met | Partial | Shared work volume in the sandbox (A) |
| Version 1 scope | Beyond | Beyond | The framework's version 1 is Odoo 16, not 20 |
| Intake form | Met | Met | |
| Questions loop | Met | Met | |
| Gate 1 | Partial | Met | "Request changes" is the framework's rejection; a separate "Reject" is clearer |
| OCA lint | Gap | Gap | Met since the fix of 2026-12-24 |
| Install, tests, coverage, criteria | Met | Partial | Met since the fixes of 2026-12-23 (B) and 2026-12-25 (G) |
| Secret scan | Gap | Gap | Met since the fix of 2026-12-23 |
| Licence scan | Partial | Partial | Met since the fix of 2026-12-26 (7) |
| Gate 2 failure to a person | Partial | Partial | Met since the fix of 2026-12-23 |
| AI review and pull request | Met | Met | |
| Gate 3 in GitHub | Met | Partial | Reviewer and commit not checked (C) |
| Gate 4 | Met | Partial | Repair after a squash merge (D) |
| Deploy and as-built | Partial | Partial | Release notes exist; the spec is kept since 2026-12-25 (H), with the release notes and what a deployment needs since 2026-12-26 (10). The deployment itself is done by people |
| Category playbooks | Gap | Teammates | Connection needed (F) |
| Knowledge graph | Gap | Teammates | Connection needed (F) |
| Odoo source, OCA, version rules | Met | Met | OCA commits fixed since 2026-12-25 (M) |
| Odoo documentation | Partial | Partial | Optional |
| Memory | Met | Met | |
| Security | Beyond | Partial | Strong design, except A |
| Run record | Met | Partial | Version and attempts are recorded since 2026-12-25 (J); the first tag is missing |
| Golden set | Gap | Gap | |

Without the teammates' two: 9 met or beyond, 13 partly, 3 missing.

## 5. Keep: better than the framework

| Your design | Framework | Why yours is better |
|---|---|---|
| A GitHub App with one-hour tokens; the agent never holds a token | Agent may run any `git` command | Much smaller damage if the agent is misled |
| Everything not listed is refused | Edits accepted automatically | Follows least privilege |
| A separate sandbox per Odoo version, without internet or secrets | One test container | Right idea; finding A completes it |
| Signed webhooks and a 10-minute check for missed ones | A GitHub trigger | A lost message does not stop a run |
| State recomputed from the history at every step | Not described | The record cannot drift |
| Retry and Cost limit gates, reminders, error workflow | Email and stop | Runs survive ordinary failures |
| Workflows generated from code, two targets, tested | Exported workflows | Changes can be reviewed and repeated |
| Request changes and Reject are separate | One rejection | Clear meaning |

**Two differences that are choices, not errors:**

- **The submitter decides Gates 1, 4 and 5.** The framework has separate owners. Keep it if it suits the team, but then C is essential.
- **No global memory level.** Safer for client isolation, but a general Odoo lesson must be learned again for each client. Move such lessons
  into the playbooks through a reviewed pull request.

## 6. Corrections for the document's author

| The document says | The repository now |
|---|---|
| Stage caps USD 10, 40, 15, 5 | USD 40, 70, 45, 35 |
| Gate 5 levels: global, client, project | Client and project only |
| Approver, release owner and curator decide; an admin decides Retry and Cost limit | The submitter decides all of them; admins get copies |
| Fill in approver and curator in `ca_settings` | No longer used |
| Release notes are missing | They are written, emailed and in the report |
| AGPL is not shown to a person | Marked in the pull request |
| Version 1 is Odoo 20 | The framework says Odoo 16 |

## 7. Not checked

- The company server: its version, credentials, backups and n8n retention.
- Whether n8n's backup includes the `ca_` data tables. They hold the audit record, so test a restore before go-live.
- Real Odoo Enterprise, real email, and real GitHub webhook deliveries.
- The teammates' unfinished playbooks and graph.
