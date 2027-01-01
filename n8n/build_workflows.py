"""
Builds the code-automation n8n workflows from code.

    python n8n/build_workflows.py              # writes n8n/workflows/laptop/ and n8n/workflows/server/

Why from code: the CA workflows share one email and page design, one set of data-table columns, one state
machine and fixed IDs. Building them here keeps those consistent and makes every change reviewable in git.
Deploy with n8n/deploy.py (see n8n/README.md). An experiment in the n8n editor is fine, but port it back
here: the next deploy overwrites it.

The two targets differ only in what cannot be the same:
  laptop: the intake form has a run mode field that defaults to a test mode.
  server: the intake form has no run mode field: every run started from the form is live.
  Three credentials have other IDs on the server's n8n (SERVER_CREDENTIAL_IDS).
Both receive GitHub's events at the same signed address (the GitHub App's webhook); on the laptop GitHub
reaches it only through a tunnel, so the automated tests send signed deliveries themselves.

Standard library only. n8n version this targets: 2.48 (node versions are pinned per node below).
"""
import json
import os
import re
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# The categories of work, from the contract, so the forms and checks here offer exactly what the runner accepts.
# Each needs a line for the intake form; without one the generator stops.
CATEGORY_HELP = {
    "enhancement": "changes how the system works, including data entry screens.",
    "report": "lists, totals or analysis over many records.",
    "form": "a printed document for one record, such as an invoice or a delivery slip.",
    "workflow": "a business process in Odoo: states, who may approve or refuse, reminders. One extra check is an Enhancement.",
    "interface": "a repeated exchange of data with another system, in or out. Data loaded once is a Conversion.",
    "conversion": "data of another system loaded once, or a few times until the go-live. A repeated exchange is an Interface.",
}
with open(os.path.join(ROOT, "contract", "request.schema.json"), encoding="utf-8") as _f:
    CATEGORIES = [c for c in json.load(_f)["properties"]["category"]["enum"] if c != "auto"]
if set(CATEGORIES) != set(CATEGORY_HELP):
    raise SystemExit(f"The categories of the contract ({', '.join(CATEGORIES)}) and of CATEGORY_HELP ({', '.join(CATEGORY_HELP)}) differ.")

# ---------------------------------------------------------------- identities
# Fixed IDs, so links between workflows and re-imports behave the same on every n8n instance.
WF_CODE_RUN = "caCodeRun0000001"
WF_DECISION = "caDecision000001"
WF_ERROR = "caErrorAlert0001"
WF_GITHUB = "caGithubEvents01"
WF_SCHEDULER = "caScheduler00001"
WF_CLIENTS = "caClients0000001"
# Credentials (n8n/README.md). Names must match; IDs are fixed, deploy.py creates the ones that are missing.
CODE_RUNNER = {"httpHeaderAuth": {"id": "abZknKDWb14Aa1J5", "name": "Code runner"}}
GATE_DECISION = {"httpHeaderAuth": {"id": "caGateDecision01", "name": "Gate decision"}}
GATE_MAIL = {"smtp": {"id": "caGateMail000001", "name": "Gate mail"}}
CA_API = {"httpHeaderAuth": {"id": "caApiToken000001", "name": "CA API"}}
CA_ADMIN = {"httpHeaderAuth": {"id": "caAdminToken0001", "name": "CA admin API"}}
N8N_API = {"httpHeaderAuth": {"id": "caN8nApiKey00001", "name": "n8n API"}}
# Google Drive (OAuth2). deploy.py creates it empty; a person enters the Google client and signs in once in n8n.
GOOGLE_DRIVE = {"googleDriveOAuth2Api": {"id": "caGoogleDrive001", "name": "Google Drive"}}
# The IDs above are the laptop's. These credentials were made by hand on the server's n8n, so they have other IDs there
# (same names and types). A credential's ID cannot be changed in n8n, so the server build uses the server's.
SERVER_CREDENTIAL_IDS = {"Code runner": "caCodeRunnerM001", "Gate decision": "caGateDecisionM1",
                         "Gate mail": "caGateMailM00001"}


def for_target(cred, target):
    """A credential as the target's n8n knows it: the same name and type, with that n8n's ID."""
    if target != "server":
        return cred
    return {t: {**c, "id": SERVER_CREDENTIAL_IDS.get(c["name"], c["id"])} for t, c in cred.items()}


DRIVE_API = "https://www.googleapis.com"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
ATTACH_ALL = "={{ Object.keys($binary ?? {}).join(',') }}"   # the email node attaches every file on its input item
# Header each httpHeaderAuth credential sends (deploy.py creates them with these names)
HEADERS = {"CA API": "X-CA-Token", "CA admin API": "X-CA-Admin-Token", "n8n API": "X-N8N-API-KEY",
           "Code runner": "X-Runner-Token", "Gate decision": "X-Gate-Token"}

RUNNER = "http://runner:8000"
RUNNER_URL = f"{RUNNER}/stage"
SELF = "http://127.0.0.1:5678"   # this n8n, from inside its container
WF_ALL_IN_ONE = "caAllInOne000001"
# Two layouts of the same design (n8n/README.md, "Layouts"):
#   split:  five workflows, one per entry point (the standard layout)
#   single: CA – all-in-one, every entry point on one canvas (for comparison)
# Both run side by side on one n8n, so each has its own web addresses; both use the same data tables.
LAYOUTS = {
    "split": {"prefix": "ca", "intake": "ca-new-run", "add_client": "ca-add-client", "client_oca": "ca-client-oca", "update_oca": "ca-update-oca",
              "close_run": "ca-close-run", "code_run": WF_CODE_RUN},
    "single": {"prefix": "ca-all", "intake": "ca-all-new-run", "add_client": "ca-all-add-client",
               "client_oca": "ca-all-client-oca", "update_oca": "ca-all-update-oca", "close_run": "ca-all-close-run", "code_run": WF_ALL_IN_ONE},
}


def use_layout(name):
    """Points the path and ID globals the builders read at the given layout."""
    global DECISION_PATH, INTAKE_PATH, INTAKE_API_PATH, GITHUB_PATH, REMINDERS_PATH, CODE_RUN_ID
    global ADD_CLIENT_PATH, CLIENTS_API_PATH, GITHUB_CHECK_PATH, CLIENT_OCA_PATH, UPDATE_OCA_PATH, OCA_SYNC_PATH
    global STOPPED_RUNS_PATH, CLOSE_RUN_API, CLOSE_RUN_FORM
    L = LAYOUTS[name]
    DECISION_PATH = f"{L['prefix']}/decision"
    INTAKE_PATH = L["intake"]
    INTAKE_API_PATH = f"{L['prefix']}/runs"
    GITHUB_PATH = f"{L['prefix']}/github"
    ADD_CLIENT_PATH = L["add_client"]
    CLIENTS_API_PATH = f"{L['prefix']}/clients"
    REMINDERS_PATH = f"{L['prefix']}/admin/reminders"
    GITHUB_CHECK_PATH = f"{L['prefix']}/admin/github-check"
    CLIENT_OCA_PATH = L["client_oca"]                       # the form that changes a client's OCA repositories
    UPDATE_OCA_PATH = L["update_oca"]                       # the form that moves them to other commits
    OCA_SYNC_PATH = f"{L['prefix']}/admin/oca-sync"         # sync the shared OCA library now (CA – scheduler)
    STOPPED_RUNS_PATH = f"{L['prefix']}/admin/stopped-runs"   # look for runs stopped in n8n now (CA – scheduler)
    CLOSE_RUN_API = f"{L['prefix']}/admin/close-run"          # check one run with n8n, and close it when it was stopped
    CLOSE_RUN_FORM = L["close_run"]                           # the admins' form for a run n8n no longer has
    CODE_RUN_ID = L["code_run"]


use_layout("split")
RUN = "$('New run').first().json"
MAX_DOC_MB = 10

# Run modes. "live" runs the real stages; every other mode is a test scenario answered by the runner's
# simulation (no AI, no cost). The machine in "Next step" decides what each stage attempt simulates.
MODES = [
    ("live", "Live: the real agent (costs money)"),
    ("sim-pass", "Test: every stage succeeds"),
    ("sim-questions", "Test: analyse asks questions first"),
    ("sim-build-questions", "Test: build asks a question"),
    ("sim-gate2-fail", "Test: build fails Gate 2"),
    ("sim-gate2-retry", "Test: build fails Gate 2 once, trying again works"),
    ("sim-review-retry", "Test: review fails once, a retry works"),
    ("sim-slow", "Test: analyse gives no result in time"),
    ("sim-github", "Test: Gate 3 through GitHub events"),
]
# How long n8n waits for a stage: the runner's own limit (STAGE_TIMEOUT_MINUTES in runner/app.py) + 10 minutes for the
# call-back retries. Time in the runner's queue does not count ("Ask the runner").
STAGE_WAIT_MINUTES = {"analyse": 70, "build": 250, "review": 100, "retro": 40, "remember": 20}

# ---------------------------------------------------------------- data tables (deploy.py creates and migrates them)
TABLES = {
    "ca_runs": [
        ("run_id", "string"), ("client", "string"), ("project", "string"), ("category", "string"),
        ("priority", "string"), ("mode", "string"), ("base_branch", "string"), ("code_repo", "string"),
        ("memory_repo", "string"), ("system", "string"), ("version", "string"), ("edition", "string"), ("status", "string"),
        ("stage", "string"), ("requested_by", "string"), ("approver", "string"), ("curator", "string"),
        ("fs_file", "string"), ("ts_file", "string"), ("documents", "string"),
        # The module the run builds (known after analyse), and the name the requester asked for (empty: the agent chose it)
        ("module", "string"), ("module_asked", "string"),
        ("rounds_analyse", "number"), ("rounds_build", "number"),
        ("gate1", "string"), ("gate2", "string"), ("gate3", "string"), ("gate4", "string"), ("gate5", "string"),
        ("branch", "string"), ("pr_url", "string"), ("commit", "string"), ("session_id", "string"),
        ("summary", "string"), ("cost_usd", "number"), ("cost_limit_usd", "number"), ("cost_by_stage", "string"),
        ("agent_minutes", "number"), ("files_changed", "string"),
        ("pending_gate", "string"), ("gate_token", "string"), ("gate_page", "string"), ("resume_url", "string"),
        ("pending_since", "date"), ("gate_expires_at", "date"), ("reminded_at", "date"),
        ("drive_folder", "string"), ("n8n_execution", "string"), ("execution_id", "string"), ("started_at", "date"), ("finished_at", "date"),
        # OCA: the client's OCA repositories for this run, each with the commit the run is fixed at ("partner-contact@<commit>";
        # at intake, plus any approved at Gate 1), and the OCA modules
        # the change depends on with the commit Gate 2 installed ("partner_firstname (OCA/partner-contact 9c28e78...)")
        ("oca_repos", "string"), ("oca_dependencies", "string"),
        # What the metrics need: every version of the runner that worked on the run, with its stages ("v1.0.0 (65c3f31eecac):
        # analyse, build · v1.1.0 (…): review"), and how often the agent ran the full Gate 2 checks in the builds, counted by the
        # sandbox: in all, and per build attempt ("3 · 1"). Empty in runs from before this was recorded, or when a count is unknown.
        ("runner_versions", "string"), ("build_checks", "number"), ("build_checks_each", "string"),
        # Only while a run whose execution ended in n8n is being closed (JSON: stopping, to send, sending); empty again once
        # its closing email is sent. Changed only by updates that name the old value, so there is one email.
        ("closing", "string"),
    ],
    "ca_run_events": [
        ("run_id", "string"), ("at", "date"), ("kind", "string"), ("stage", "string"), ("gate", "string"),
        ("outcome", "string"), ("actor", "string"), ("detail", "string"), ("request_id", "string"),
        ("session_id", "string"), ("cost_usd", "number"), ("execution_id", "string"),
    ],
    "ca_memory_decisions": [
        ("run_id", "string"), ("client", "string"), ("project", "string"), ("candidate_id", "string"),
        ("decision", "string"), ("statement", "string"), ("original_statement", "string"),
        ("evidence", "string"), ("suggested_level", "string"), ("final_level", "string"),
        ("sensitive", "boolean"), ("curator", "string"), ("decided_at", "date"),
    ],
    "ca_settings": [
        # approver_email: only used when admin_emails is empty; curator_email: not used any more (the submitter decides)
        ("approver_email", "string"), ("sender_email", "string"), ("n8n_url", "string"), ("max_rounds", "number"),
        ("curator_email", "string"), ("gate_expiry_hours", "number"), ("reminder_hours", "number"),
        ("gate4_enabled", "boolean"), ("admin_emails", "string"),
        # The company's email domains (comma-separated). Every address typed on a form or sent by API must be on one of
        # them, because decision links go to it. Empty: the domains of admin_emails.
        ("email_domains", "string"),
        # Google Drive copies of the documents people review (n8n/README.md, "Google Drive"); off until set up
        ("drive_enabled", "boolean"), ("drive_root_folder_id", "string"),
        # Agent cost limit per run in USD (0: none). Reaching it opens the Cost limit gate before the next stage.
        ("max_run_cost_usd", "number"),
    ],
    # The client register: one row per client, written by CA – clients ("Add a client"). No secret in it: GitHub
    # access comes from the GitHub App installed on the client's repositories.
    "ca_clients": [
        ("client", "string"), ("display_name", "string"), ("code_repo", "string"), ("memory_repo", "string"),
        ("default_branch", "string"), ("system", "string"), ("version", "string"), ("edition", "string"),
        ("active", "boolean"), ("added_by", "string"), ("added_at", "date"), ("changed_by", "string"),
        ("changed_at", "date"),
        # The OCA repositories the client runs in production, each with the commit it is fixed at (comma-separated, names on
        # github.com/OCA: "partner-contact@<40 characters>, server-ux@..."). Only these may be dependencies of the client's
        # modules. A name without a commit (from before commits were fixed) is fixed by the weekly sync. Empty: no OCA.
        ("oca_repos", "string"),
    ],
    # Every change to a client's OCA repositories, one row per repository: added, removed, its commit fixed for the first time,
    # or updated. Appended, never changed. commit_before and commit_after are full commits ('' when there is none).
    "ca_client_events": [
        ("client", "string"), ("at", "date"), ("kind", "string"), ("repo", "string"), ("commit_before", "string"),
        ("commit_after", "string"), ("actor", "string"), ("run_id", "string"), ("detail", "string"),
    ],
}
COLTYPE = {t: dict(cols) for t, cols in TABLES.items()}
# ca_runs columns the state machine recomputes at every step (the row is a projection of the run's history)
STATE_COLUMNS = ["status", "stage", "category", "module", "rounds_analyse", "rounds_build", "gate1", "gate2", "gate3", "gate4",
                 "gate5", "branch", "pr_url", "commit", "session_id", "summary", "cost_usd", "cost_limit_usd",
                 "cost_by_stage", "agent_minutes", "files_changed", "pending_gate",
                 "gate_token", "gate_page", "resume_url", "pending_since", "gate_expires_at", "reminded_at",
                 "finished_at", "oca_repos", "oca_dependencies", "runner_versions", "build_checks", "build_checks_each"]


# The intake form's client list comes from ca_clients. A Form Trigger's options are fixed in the workflow, so
# deploy.py and CA – clients ("Add a client") write the current list into it; the generated files hold a
# placeholder until then.
CLIENT_PLACEHOLDER = "(no client yet: add one with the Add a client form)"
# The Odoo versions a client may be registered on: the versions the runner builds and tests on (runner/stages.py
# ODOO_VERSIONS: the Odoo source the agent reads, a Gate 2 sandbox per version, and the OCA library per version at
# /refs/oca-<version>). Community or Enterprise, each. A client on another version could be saved, but every real run
# for it would stop at analyse: add a version here only once the runner has it.
ODOO_VERSIONS = ["20.0", "16.0"]


def client_label(row):
    """How a client appears in the intake form's list: 'Acme Sdn Bhd (acme)'. Read the form takes the key back."""
    return f"{row.get('display_name') or row['client']} ({row['client']})"


def set_client_options(workflow, clients):
    """Writes the active clients into every intake form of a workflow (the CA – clients JS does the same).
    Returns how many forms were changed."""
    labels = sorted((client_label(c) for c in clients if c.get("client") and c.get("active") is not False),
                    key=str.lower) or [CLIENT_PLACEHOLDER]
    changed = 0
    for node in workflow["nodes"]:
        if node["type"] == "n8n-nodes-base.formTrigger" and node["name"].endswith("Intake form"):
            for field in node["parameters"]["formFields"]["values"]:
                if field.get("fieldName") == "client":
                    field["fieldOptions"] = {"values": [{"option": x} for x in labels]}
                    field.pop("defaultValue", None)
                    changed += 1
    return changed


# The first field of every form. The n8n login may be shared, so people say who they are; the address is checked against
# ca_settings.email_domains (companyEmail in PEOPLE_JS).
EMAIL_FIELD = {"fieldLabel": "Your company email", "fieldName": "email", "fieldType": "email", "requiredField": True,
               "placeholder": "name@company.com"}


# ---------------------------------------------------------------- design (emails, pages, forms)
# One palette for everything a person sees. Emails use inline styles (mail clients drop most CSS).
C = {"ink": "#111827", "muted": "#6b7280", "line": "#e5e7eb", "bg": "#f3f4f6", "card": "#ffffff",
     "brand": "#0f172a", "accent": "#1d4ed8", "accent_soft": "#eff6ff", "ok": "#047857", "ok_soft": "#ecfdf5",
     "bad": "#b91c1c", "bad_soft": "#fef2f2", "warn": "#92400e", "warn_soft": "#fffbeb",
     "font": "-apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"}

# The Markdown renderer for the agent's texts: a file of its own, so its tests run the same code (tests/test_markdown.js).
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "markdown.js"), encoding="utf-8") as _f:
    MARKDOWN_JS = _f.read()

# Who gets what (n8n/README.md, "Who gets which email"). Used by every node that checks or picks an address.
PEOPLE_JS = r"""
// ---- people (generated by n8n/build_workflows.py; same block in every CA node that picks an email address)
const emailsOf = (text) => [...new Map((Array.isArray(text) ? text : String(text ?? '').split(/[;,\s]+/)).filter(Boolean).map((e) => [String(e).toLowerCase(), String(e)])).values()];
const adminsOf = (s) => emailsOf(s?.admin_emails || s?.approver_email);
const without = (list, person) => list.filter((e) => e.toLowerCase() !== String(person ?? '').toLowerCase());
const domainsOf = (s) => {
  const set = emailsOf(s?.email_domains).map((d) => d.toLowerCase().replace(/^@/, ''));
  return set.length ? set : [...new Set(adminsOf(s).map((e) => e.toLowerCase().split('@')[1]).filter(Boolean))];
};
// One address on a company domain, in lowercase; anything else is refused with the reason. The login of the forms may be
// shared, so the address is what the person typed: decision links go to it, and only to the company.
function companyEmail(value, s) {
  const email = String(value ?? '').trim().toLowerCase(), domains = domainsOf(s);
  if (!email) return { email: '', error: 'Company email is required.' };
  if (email.length > 254 || !/^[a-z0-9._%+'-]+@[a-z0-9-]+(\.[a-z0-9-]+)+$/.test(email)) return { email: '', error: 'Company email must be one email address, for example name@company.com.' };
  if (!domains.includes(email.split('@')[1])) return { email: '', error: `Company email must end with ${domains.map((d) => '@' + d).join(' or ')} (you entered ${email}).` };
  return { email, error: '' };
}
"""

# JavaScript shared by every node that renders an email or a page.
LIB_JS = PEOPLE_JS + r"""
// ---- shared rendering helpers (generated by n8n/build_workflows.py; same block in every CA node that renders HTML)
const C = __PALETTE__;
const esc = (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
__MARKDOWN__
const badge = (text, fg, bg) => `<span style="display:inline-block;white-space:nowrap;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600;color:${fg};background:${bg}">${esc(text)}</span>`;
const factsTable = (rows) => `<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;font-size:14px">${
  rows.filter(([, v]) => v !== undefined && v !== null && v !== '').map(([k, v]) => `<tr><td style="padding:6px 12px 6px 0;color:${C.muted};width:150px;vertical-align:top">${esc(k)}</td><td style="padding:6px 0;color:${C.ink}">${v}</td></tr>`).join('')}</table>`;
const dataTable = (head, rows) => `<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;font-size:14px;margin:0 0 12px">`
  + `<tr>${head.map((h) => `<th style="text-align:left;padding:8px 10px;background:${C.bg};color:${C.muted};font-weight:600;border-bottom:1px solid ${C.line}">${esc(h)}</th>`).join('')}</tr>`
  + rows.map((r) => `<tr>${r.map((c) => `<td style="padding:8px 10px;border-bottom:1px solid ${C.line};vertical-align:top;color:${C.ink}">${c}</td>`).join('')}</tr>`).join('') + '</table>';
const callout = (html, fg, bg) => `<div style="padding:12px 14px;border-radius:8px;background:${bg};color:${fg};font-size:14px;margin:0 0 16px">${html}</div>`;
// What is wrong with a merge, for the Gate 4 page, the confirmation page and the admins' email (merge_check, see githubOutcome).
const mergeProblems = (m) => callout(`<strong>The merge could not be verified.</strong><ul style="margin:6px 0 0;padding-left:20px">${m.problems.map((p) => `<li>${esc(cap(p))}</li>`).join('')}</ul>`, C.bad, C.bad_soft);
const button = (href, label) => `<a href="${esc(href)}" style="display:inline-block;background:${C.accent};color:#ffffff;text-decoration:none;font-weight:600;font-size:15px;padding:12px 22px;border-radius:8px">${esc(label)}</a>`;
const link = (href, label) => `<a href="${esc(href)}" style="color:${C.accent}">${esc(label ?? href)}</a>`;
const cap = (t) => String(t ?? '').replace(/^./, (c) => c.toUpperCase());
// Dates from data tables may arrive as Date objects, ISO text or SQL text: one reader for all of them.
function toDT(v) {
  if (v === null || v === undefined || v === '') return null;
  if (v instanceof Date) return DateTime.fromJSDate(v);
  if (DateTime.isDateTime(v)) return v;
  const s = String(v);
  for (const parse of [DateTime.fromISO, DateTime.fromSQL, DateTime.fromRFC2822, DateTime.fromHTTP]) {
    const d = parse(s, { zone: 'utc' });
    if (d.isValid) return d;
  }
  const d = DateTime.fromJSDate(new Date(s));
  return d.isValid ? d : null;
}
const catLabel = (c) => c === 'auto' ? 'Not sure yet (the agent suggests one)' : cap(c);
const when = (v) => { const d = toDT(v); return d ? d.setZone($now.zone).toFormat('d LLL yyyy, HH:mm') : ''; };
const runFacts = (r) => factsTable([
  ['Run', `<strong>${esc(r.run_id)}</strong>`],
  ['Project', esc(r.project)],
  ['Client', esc(r.client)],
  ['Category', esc(catLabel(r.category))],
  ['Priority', esc(cap(r.priority))],
  ['Requested by', esc(r.requested_by)],
  ['Mode', r.mode === 'live' ? badge('Live', C.ok, C.ok_soft) : badge('Test: sample results, no AI, no cost', C.warn, C.warn_soft)],
]);
// A whole email: brand bar, title, intro, facts, body, optional button, footer.
function emailHtml({ preheader, kicker, title, intro, facts, body, cta, ctaNote, footer }) {
  return `<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:${C.bg};font-family:${C.font};color:${C.ink}">
<div style="display:none;max-height:0;overflow:hidden">${esc(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:${C.bg};padding:24px 12px"><tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:640px;background:${C.card};border:1px solid ${C.line};border-radius:12px;overflow:hidden">
<tr><td style="background:${C.brand};padding:16px 28px;color:#ffffff;font-size:15px;font-weight:600;letter-spacing:.2px">Code automation</td></tr>
<tr><td style="padding:28px 28px 8px">
<div style="font-size:12px;font-weight:600;letter-spacing:.6px;text-transform:uppercase;color:${C.accent};margin:0 0 6px">${esc(kicker)}</div>
<div style="font-size:22px;font-weight:600;line-height:1.3;margin:0 0 10px">${esc(title)}</div>
<div style="font-size:15px;line-height:1.55;color:#374151;margin:0 0 18px">${intro}</div>
</td></tr>
<!--copy-->
${facts ? `<tr><td style="padding:0 28px"><div style="border-top:1px solid ${C.line};border-bottom:1px solid ${C.line};padding:10px 0">${facts}</div></td></tr>` : ''}
<tr><td style="padding:20px 28px 8px;font-size:14px;line-height:1.6;color:${C.ink}">${body}</td></tr>
${cta ? `<!--action--><tr><td style="padding:8px 28px 4px">${cta}</td></tr><tr><td style="padding:8px 28px 0;font-size:13px;color:${C.muted}">${ctaNote ?? ''}</td></tr><!--/action-->` : ''}
<tr><td style="padding:24px 28px 26px;font-size:12px;line-height:1.5;color:${C.muted}">${footer}</td></tr>
</table></td></tr></table></body></html>`;
}
const runFooter = (r, executionUrl) => `Run ${esc(r.run_id)} · sent by the code-automation framework`
  + (executionUrl ? `<!--action--> · <a href="${esc(executionUrl)}" style="color:${C.muted}">open in n8n</a><!--/action-->` : '');
// The admins' copy of an email: the same content, for information only. Every button and link is taken out (the text of
// a link stays), so a copy can never be used to decide.
const adminCopy = (html, sentTo) => String(html).replace(/<!--action-->[\s\S]*?<!--\/action-->/g, '').replace(/<a\b[^>]*>([\s\S]*?)<\/a>/gi, '$1')
  .replace('<!--copy-->', () => `<tr><td style="padding:0 28px 4px">${callout(`<strong>Copy for the admins.</strong> No action is needed. The original went to ${esc(sentTo)}.`, C.accent, C.accent_soft)}</td></tr>`);
const copySubject = (subject) => String(subject).replace(/^(\[[^\]]*\]) /, '$1 Copy · ');
const GATE_NAMES = { questions: 'Questions', gate1: 'Gate 1', gate2: 'Gate 2', gate3: 'Gate 3', gate4: 'Gate 4', gate5: 'Gate 5', retry: 'Retry', budget: 'Cost limit' };
const errText = (e) => typeof e === 'string' ? e : (e?.message || e?.description || JSON.stringify(e ?? {}));
// A duration for people: seconds under a minute, minutes under 90 minutes, hours after that.
const dur = (sec) => { const x = Math.max(0, Number(sec) || 0); return x < 60 ? `${Math.round(x)} s` : x < 5400 ? `${Math.round(x / 60)} min` : `${(x / 3600).toFixed(1)} hours`; };
const usdText = (n, mode) => `USD ${(Number(n) || 0).toFixed(2)}${mode && mode !== 'live' ? ' (sample figures: nothing was charged)' : ''}`;
// Why a Google Drive copy could not be saved, in plain words for the reader (the run log keeps Google's message).
function drivePlain(reason, notSetUp) {
  const r = String(reason ?? '').toLowerCase();
  if (notSetUp) return 'Google Drive is switched on, but no Drive folder is set for the client folders.';
  if (/access token|credential|unauthori[sz]ed|invalid_grant|401/.test(r)) return 'Google Drive is not connected to the automation yet, or its sign-in has expired.';
  if (/404|not (be )?found|notfound/.test(r)) return 'The Drive folder for the client folders was not found, or the automation has no access to it.';
  if (/403|permission|insufficient|forbidden/.test(r)) return 'The automation is not allowed to write to the Drive folder.';
  return 'Google Drive did not answer as expected.';
}
// Documents (Google Docs, the run report): plain semantic HTML, which Drive turns into its own headings, lists and
// tables, and which also reads well in a browser. Their Markdown goes through docMd (n8n/markdown.js).
const docTable = (head, rows) => MD_DOC.table(head.map(esc), rows, head.map(() => 'left'));
function docHtml({ kicker, title, rows, note, body }) {
  const row = ([k, v]) => `<tr><td style="border:1px solid #d1d5db;padding:5px 8px;color:#6b7280;width:170px;vertical-align:top">${esc(k)}</td><td style="border:1px solid #d1d5db;padding:5px 8px;vertical-align:top">${v}</td></tr>`;
  return `<!DOCTYPE html><html><head><meta charset="utf-8"><title>${esc(title)}</title></head>
<body style="font-family:Arial,Helvetica,sans-serif;font-size:11pt;line-height:1.45;color:#111827;max-width:820px;margin:32px auto;padding:0 20px">
<p style="color:#1d4ed8;font-size:9pt;font-weight:bold;letter-spacing:.04em">CODE AUTOMATION · ${esc(kicker).toUpperCase()}</p>
<h1 style="margin:4px 0 14px">${esc(title)}</h1>
<table style="border-collapse:collapse;font-size:10pt">${rows.map(row).join('')}</table>
${note ? `<p style="color:#6b7280;font-size:9pt">${esc(note)}</p>` : ''}
${body}
</body></html>`;
}
// Which versions of the runner worked on the run, and how often the agent ran the full Gate 2 checks in its builds, as text
// in the run's record. Both come from the runner's results. What a result does not say is "not recorded", never a guess.
const NOT_RECORDED = 'not recorded';
const readList = (text) => String(text ?? '').split(' · ').filter(Boolean);
function addVersion(text, version, stage) {          // "v1 (abc): analyse, build · v2 (def): review"
  const list = readList(text).map((x) => { const at = x.lastIndexOf(': '); return { v: x.slice(0, at), stages: x.slice(at + 2).split(', ') }; });
  const v = String(version || NOT_RECORDED).replace(/ · /g, ' ').slice(0, 200);
  let x = list.find((y) => y.v === v);
  if (!x) list.push(x = { v, stages: [] });
  if (!x.stages.includes(stage)) x.stages.push(stage);
  return list.map((y) => `${y.v}: ${y.stages.join(', ')}`).join(' · ');
}
const addBuildChecks = (text, n) => [...readList(text), Number.isInteger(n) ? String(n) : NOT_RECORDED].join(' · ');
const sumBuildChecks = (text) => { const l = readList(text); return l.length && !l.includes(NOT_RECORDED) ? l.reduce((n, x) => n + Number(x), 0) : null; };
// The run report's rows. A run from before this was recorded says so.
const recordRows = (row) => {
  const versions = readList(row?.runner_versions), each = readList(row?.build_checks_each);
  return [['Runner version', esc(versions.length ? versions.map((x) => versions.length > 1 ? x : x.slice(0, x.lastIndexOf(': '))).join(' · ') : NOT_RECORDED)],
    ['Checks run by the agent', esc(!versions.length ? NOT_RECORDED : !each.length ? 'no build'
      : each.length === 1 ? (each[0] === NOT_RECORDED ? NOT_RECORDED : `${each[0]} in the build`)
      : `${sumBuildChecks(row.build_checks_each) ?? 'total ' + NOT_RECORDED} in ${each.length} builds (${each.join(' · ')})`)]];
};
""".replace("__PALETTE__", json.dumps(C)).replace("__MARKDOWN__", MARKDOWN_JS.strip())

# A client's OCA repositories as text and as a list. The same block in every node that reads or writes them.
OCA_JS = r"""
// ---- OCA repositories, each with the commit it is fixed at: "partner-contact@<40 characters>, server-ux" (generated)
const ocaEntry = (x) => {
  if (x && typeof x === 'object') return { repo: x.repo, commit: x.commit ?? '' };
  const [repo, commit = ''] = String(x).trim().toLowerCase().split('@');
  return { repo, commit };
};
// A repository named twice counts once, with the commit named first.
const ocaEntries = (v) => {
  const out = [];
  for (const x of (Array.isArray(v) ? v : String(v ?? '').split(/[,;\s]+/)).filter(Boolean)) {
    const e = ocaEntry(x), had = out.find((o) => o.repo === e.repo);
    if (!had) out.push(e); else had.commit = had.commit || e.commit;
  }
  return out;
};
const ocaWord = (e) => e.commit ? `${e.repo}@${e.commit}` : e.repo;
const ocaWords = (list) => list.map(ocaWord);
const ocaShort = (commit) => String(commit ?? '').slice(0, 12);
const ocaPlain = (list) => list.length ? list.map((e) => e.commit ? `${e.repo} at ${ocaShort(e.commit)}` : e.repo).join(', ') : 'none';
// What changed between two lists, one line per repository (ca_client_events).
const ocaChanges = (before, now) => [...new Set([...before, ...now].map((e) => e.repo))].map((repo) => {
  const b = before.find((e) => e.repo === repo), n = now.find((e) => e.repo === repo);
  const kind = !b ? 'added' : !n ? 'removed' : b.commit === n.commit ? '' : b.commit ? 'updated' : 'commit fixed';
  return { repo, kind, commit_before: b?.commit ?? '', commit_after: n?.commit ?? '' };
}).filter((x) => x.kind);
"""

# The module name a requester may ask for: its rules, once, for the form and the API. What needs the client's repositories (is the name taken?) is
# checked by the runner before Claude is called (runner/stages.py, name_taken).
MODULE_NAME_JS = r"""
// ---- the module name (generated). Only capital letters and spaces are tidied; anything else that is wrong is said, never changed silently.
const moduleName = (v) => {
  const typed = String(v ?? '').trim(), name = typed.toLowerCase().replace(/\s+/g, '_');
  const why = !name ? '' : /^[0-9]/.test(name) ? 'it starts with a digit; start with a letter'
    : !/^[a-z0-9_]+$/.test(name) ? 'use only the letters a to z, digits and underscores (_)'
    : !/^[a-z]/.test(name) ? 'start with a letter'
    : name.length < 2 ? 'it is too short' : name.length > 63 ? `it has ${name.length} characters; at most 63 are possible` : '';
  return { name, typed, error: why ? `Module name "${typed.slice(0, 80)}" cannot be used: ${why}. For example: tm_sale_credit_limit. Leave it empty and the agent chooses one.` : '' };
};
"""

# The same, for emails and pages (needs esc and C of the shared design).
OCA_HTML_JS = r"""
const ocaHtmlOf = (e) => `<code>OCA/${esc(e.repo)}</code>` + (e.commit ? ` <span style="color:${C.muted}">at ${esc(ocaShort(e.commit))}</span>` : '');
const ocaHtmlList = (list) => list.length ? list.map(ocaHtmlOf).join(', ') : 'none';
const ocaCommitLink = (repo, commit) => commit ? `<a href="https://github.com/OCA/${esc(repo)}/commit/${esc(commit)}" style="color:${C.accent}"><code>${esc(ocaShort(commit))}</code></a>` : 'not fixed';
const ocaChangesTable = (changes) => dataTable(['Repository', 'Commit before', 'Commit now', 'What changed'], changes.map((x) => [`<code>OCA/${esc(x.repo)}</code>`,
  x.kind === 'added' ? '-' : ocaCommitLink(x.repo, x.commit_before), x.kind === 'removed' ? '-' : ocaCommitLink(x.repo, x.commit_after),
  x.kind === 'updated' ? `<a href="https://github.com/OCA/${esc(x.repo)}/compare/${esc(x.commit_before)}...${esc(x.commit_after)}" style="color:${C.accent}">Compare on GitHub</a>` : { added: 'Added', removed: 'Removed', 'commit fixed': 'Fixed for the first time' }[x.kind]]));
"""

# Every run of a node in this execution, oldest first. Used by the state machine and the notices.
HISTORY_JS = OCA_JS.strip() + r"""

// ---- run history (generated by n8n/build_workflows.py)
function runsOf(name) {
  const out = [];
  if (!$(name).isExecuted) return out;
  for (let r = 0; r < 500; r++) {
    let items;
    try { items = $(name).all(0, r); } catch (e) { break; }   // throws past the last run
    if (items && items.length) out.push(items[0].json);
  }
  return out;
}
// "claude-opus-5-5" -> "Opus 5.5"; anything else (an alias) as it is.
function modelName(id) {
  const m = /^claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?$/.exec(String(id ?? ''));
  return m ? `${m[1][0].toUpperCase()}${m[1].slice(1)} ${m[2]}${m[3] ? '.' + m[3] : ''}` : String(id ?? '');
}
// Per stage, in the order the stages first ran: attempts, agent minutes, agent cost, and the model and effort the
// agent ran with (the latest attempt's; '-' when no agent ran, e.g. a test run or the memory commit).
function stageFigures(results) {
  const out = [];
  for (const r of results) {
    if (!r.stage) continue;
    let s = out.find((x) => x.stage === r.stage);
    if (!s) out.push(s = { stage: r.stage, attempts: 0, seconds: 0, minutes: 0, cost_usd: 0, agent: '-' });
    s.attempts += 1;
    const a = r.body?.agent;
    if (a?.model) s.agent = `${modelName(a.model)}${a.effort ? ', ' + a.effort : ''}`;
    s.seconds = Math.round(s.seconds + (Number(r.body?.duration_seconds) || 0));
    s.minutes = Math.round(s.seconds / 6) / 10;
    s.cost_usd = Math.round((s.cost_usd + (Number(r.body?.cost_usd) || 0)) * 100) / 100;
  }
  return out;
}
// OCA: the repositories the submitter added or declined at Gate 1 (with Approve), and the OCA modules the change
// depends on: those of the latest build or review that finished, with the commit Gate 2 installed.
const ocaDecisionsOf = (decisions) => decisions.filter((d) => d.gate === 'gate1' && d.answer?.decision === 'Approve')
  .flatMap((d) => (d.answer.oca ?? []).map((o) => ({ repo: o.repo, modules: o.modules ?? [], added: !!o.added, commit: o.commit ?? '', decided_by: d.answer.actor ?? '' })));
const ocaDepsOf = (results) => results.filter((r) => ['build', 'review'].includes(r.stage) && r.body?.status === 'done')
  .at(-1)?.body?.details?.oca_dependencies ?? [];
// Licences a person has to look at: the runner's sentences (adapters/odoo/licences.py), of the latest build or review that finished, or
// of the last draft before there was one. Nothing for a run without a finding, or from before the runner looked.
const licencesOf = (results) => results.filter((r) => ['analyse', 'build', 'review'].includes(r.stage) && r.body?.status === 'done')
  .at(-1)?.body?.details?.license_warnings ?? [];
// The run's OCA repositories with their commits: the client's when the run started, plus those added at Gate 1. For a client whose
// commits were not fixed yet, the ones the runner fixed for this run at analyse.
const ocaReposOf = (run, decisions, results) => {
  const seen = results.flatMap((r) => r.body?.details?.oca?.repos ?? []);
  return ocaEntries([...(run.oca_repos ?? []), ...ocaDecisionsOf(decisions).filter((o) => o.added)])
    .map((e) => e.commit ? e : { ...e, commit: seen.filter((s) => s.repo === e.repo).at(-1)?.commit ?? '' });
};
// The run's as-built spec as the retro wrote it, with the release notes and what a deployment needs (filed below it), and what its
// header in the client's memory names (remember files it). Null when the retro wrote none. The commit: the merged one (Gate 3), else the last one Gate 2 checked.
const asBuiltOf = (decisions, results) => {
  const done = (stage) => results.filter((r) => r.stage === stage && r.body?.status === 'done').at(-1)?.body;
  const retro = done('retro'), review = done('review'), text = String(retro?.details?.ts_asbuilt ?? '');
  if (!text.trim()) return null;
  const merged = decisions.filter((d) => d.gate === 'gate3' && d.answer?.outcome === 'Merged').at(-1)?.answer.merge_check?.commit;
  const below = Object.fromEntries(['release_notes', 'deployment'].map((k) => [k, String(retro.details[k] ?? '')]).filter(([, v]) => v.trim()));
  return { text, ...below, module: retro.details.module || done('analyse')?.details?.module || '', module_version: retro.details.module_version ?? '',
    pull_request: review?.pull_request?.url ?? '', commit: merged || review?.commit || done('build')?.commit || '' };
};
const history = () => ({
  steps: runsOf('Continue'),                                     // every transition the machine took
  results: runsOf('Stage result').filter((r) => !r.keep_waiting),        // every stage result (or its absence)
  decisions: runsOf('Decision received').filter((d) => !d.keep_waiting),  // every gate answer (or expiry)
});
"""

# Theme for the n8n intake form, through n8n's own form variables (stable across n8n upgrades).
FORM_CSS = f""":root {{
  --font-family: {C['font']};
  --font-size-body: 14px;
  --font-size-label: 14px;
  --font-size-input: 15px;
  --font-size-header: 24px;
  --font-size-paragraph: 15px;
  --font-size-subheader: 15px;
  --color-background: {C['bg']};
  --color-card-bg: {C['card']};
  --color-card-border: {C['line']};
  --color-card-shadow: rgba(15, 23, 42, 0.06);
  --color-header: {C['ink']};
  --color-header-subtext: {C['muted']};
  --color-label: #374151;
  --color-input-border: #d1d5db;
  --color-input-text: {C['ink']};
  --color-focus-border: {C['accent']};
  --color-submit-btn-bg: {C['accent']};
  --color-submit-btn-text: #ffffff;
  --color-required: {C['bad']};
  --color-error: {C['bad']};
  --color-link: {C['accent']};
  --color-html-text: #374151;
  --color-html-link: {C['accent']};
  --border-radius-card: 12px;
  --card-border-radius: 12px;
  --border-radius-input: 8px;
  --container-width: 560px;
  --padding-card: 32px;
  --card-padding: 32px;
  --submit-btn-height: 46px;
}}
body::before {{
  content: "Code automation";
  display: block;
  background: {C['brand']};
  color: #ffffff;
  font-weight: 600;
  font-size: 15px;
  padding: 14px 24px;
  text-align: left;
}}
.form-header {{ text-align: left; }}
.form-header h1 {{ font-weight: 600; margin-bottom: 6px; }}
.form-header p {{ color: {C['muted']}; line-height: 1.55; }}
button[type="submit"] {{ font-weight: 600; }}
"""


def nid(wf, name):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"code-automation/{wf}/{name}"))


class WF:
    def __init__(self, key, wid, name, target):
        self.key, self.id, self.name, self.target = key, wid, name, target
        self.nodes, self.conn = [], {}

    def add(self, name, ntype, version, params, pos, **extra):
        if "credentials" in extra:
            extra["credentials"] = for_target(extra["credentials"], self.target)
        self.nodes.append({"parameters": params, "id": nid(self.key, name), "name": name, "type": ntype,
                           "typeVersion": version, "position": list(pos), **extra})
        return name

    def link(self, src, dst, out=0):
        outs = self.conn.setdefault(src, {"main": []})["main"]
        while len(outs) <= out:
            outs.append([])
        outs[out].append({"node": dst, "type": "main", "index": 0})

    def chain(self, *names):
        for a, b in zip(names, names[1:]):
            self.link(a, b)

    def note(self, name, pos, text, width=420, height=200):
        self.add(name, "n8n-nodes-base.stickyNote", 1, {"content": text, "width": width, "height": height}, pos)

    def done(self, settings):
        self.settings = settings
        return self

    def absorb(self, other, prefix, dx, dy):
        """Copies another workflow's nodes into this one (single layout): names get the section prefix, every
        reference to them ($('Name') in code and expressions, connections) follows, and positions shift."""
        import copy
        ren = {n["name"]: prefix + n["name"] for n in other.nodes}
        order = sorted(ren, key=len, reverse=True)

        def rewrite(v):
            if isinstance(v, str):
                for old in order:
                    v = v.replace(f"$('{old}')", f"$('{ren[old]}')").replace(f'$("{old}")', f'$("{ren[old]}")')
                return v
            if isinstance(v, list):
                return [rewrite(x) for x in v]
            if isinstance(v, dict):
                return {k: rewrite(x) for k, x in v.items()}
            return v

        for n in other.nodes:
            m = copy.deepcopy(n)
            old = n["name"]
            # a name built at run time cannot follow: it would work in the six workflows and fail here
            loose = re.findall(r"\$\(\s*[^'\"\s\\][^)]*\)", json.dumps(n["parameters"], ensure_ascii=False))
            assert not (loose and prefix), f"{other.name}, '{old}': write the node's name out in {loose}"
            m["name"] = ren[old]
            m["parameters"] = rewrite(m["parameters"])
            m["position"] = [n["position"][0] + dx, n["position"][1] + dy]
            m["id"] = nid(f"{self.key}/{other.key}", old)
            if "webhookId" in m:
                m["webhookId"] = nid(f"{self.key}/{other.key}", old + "/webhook")
            self.nodes.append(m)
        for src, c in other.conn.items():
            self.conn[ren[src]] = {"main": [[{**t, "node": ren[t["node"]]} for t in outs] for outs in c["main"]]}

    def dump(self, settings=None):
        settings = self.settings if settings is None else settings
        names = [n["name"] for n in self.nodes]
        assert len(names) == len(set(names)), "duplicate node names"
        for src, c in self.conn.items():
            assert src in names, src
            for outs in c["main"]:
                for t in outs:
                    assert t["node"] in names, t["node"]
        for n in self.nodes:
            for name in re.findall(r"""\$\((['"])(.*?)\1\)""", json.dumps(n["parameters"], ensure_ascii=False).replace('\\"', '"')):
                assert name[1] in names, f"{self.name}: '{n['name']}' refers to '{name[1]}', which does not exist"
        # n8n 2.x refuses to open a form whose later nodes include a Respond to Webhook node (every visit fails).
        kinds = {n["name"]: n["type"] for n in self.nodes}
        for form in [n for n in names if kinds[n] == "n8n-nodes-base.formTrigger"]:
            seen, todo = set(), [form]
            while todo:
                for outs in self.conn.get(todo.pop(), {}).get("main", []):
                    for t in outs:
                        if t["node"] not in seen:
                            seen.add(t["node"]); todo.append(t["node"])
            bad = [n for n in seen if kinds[n] == "n8n-nodes-base.respondToWebhook"]
            assert not bad, f"{self.name}: '{form}' leads to Respond to Webhook node(s) {bad}; n8n would refuse the form"
        data = {"id": self.id, "name": self.name, "nodes": self.nodes, "connections": self.conn,
                "settings": {"executionOrder": "v1", **settings}, "active": False, "pinData": {}}
        folder = os.path.join(HERE, "workflows", self.target)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{self.key}.json")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print(f"wrote {os.path.relpath(path, ROOT)} ({len([n for n in self.nodes if 'stickyNote' not in n['type']])} nodes)")


# ---------------------------------------------------------------- node helpers

def table(name):
    return {"__rl": True, "mode": "name", "value": name}


def mapping(tname, values):
    schema = [{"id": k, "displayName": k, "required": False, "defaultMatch": False, "display": True,
               "type": "dateTime" if COLTYPE[tname][k] == "date" else COLTYPE[tname][k], "canBeUsedToMatch": True,
               "readOnly": False, "removed": False} for k in values]
    return {"mappingMode": "defineBelow", "value": values, "matchingColumns": [], "schema": schema,
            "attemptToConvertTypes": False, "convertFieldsToString": False}


def row_filter(column, value):
    return {"conditions": [{"keyName": column, "condition": "eq", "keyValue": value}]}


def runs_update(wf, name, pos, values, run_id=f"={{{{ {RUN}.run_id }}}}", only=(), **extra):
    """only: more conditions the row must meet; when it does not, nothing is changed and the flow ends there."""
    return wf.add(name, "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "update", "dataTableId": table("ca_runs"), "matchType": "allConditions",
        "filters": {"conditions": [*row_filter("run_id", run_id)["conditions"], *only]}, "columns": mapping("ca_runs", values), "options": {}}, pos, **extra)


# n8n lets the node that is at work finish when an execution is stopped: that must not reopen a run closed as stopped.
NOT_STOPPED = tuple({"keyName": "status", "condition": "neq", "keyValue": x} for x in ("stopped", "closed by an admin"))


def runs_get(wf, name, pos, column, value):
    return wf.add(name, "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "get", "dataTableId": table("ca_runs"), "matchType": "allConditions",
        "filters": row_filter(column, value), "returnAll": False, "limit": 1}, pos, alwaysOutputData=True)


def insert(wf, name, pos, tname, values, **extra):
    return wf.add(name, "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "insert", "dataTableId": table(tname),
        "columns": mapping(tname, values), "options": {}}, pos, **extra)


def insert_events(wf, name, pos):
    """Writes every input item as one row of ca_run_events (append-only: never updated, never deleted)."""
    return insert(wf, name, pos, "ca_run_events", {k: f"={{{{ $json.{k} }}}}" for k, _ in TABLES["ca_run_events"]})


def read_clients(wf, name, pos):
    """Every row of ca_clients (the client register). One empty item when there is none."""
    return wf.add(name, "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "get", "dataTableId": table("ca_clients"), "returnAll": True}, pos,
        alwaysOutputData=True)


def read_settings(wf, name, pos):
    return wf.add(name, "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "get", "dataTableId": table("ca_settings"),
        "returnAll": False, "limit": 1}, pos, alwaysOutputData=True)


def code(wf, name, pos, js, lib=False, history=False, **extra):
    body = (LIB_JS.strip() + "\n\n" if lib else "") + (HISTORY_JS.strip() + "\n\n" if history else "") + js.strip() + "\n"
    return wf.add(name, "n8n-nodes-base.code", 2, {"jsCode": body}, pos, **extra)


def condition(left, op_type, operation, right="", single=False):
    op = {"type": op_type, "operation": operation}
    if single:
        op["singleValue"] = True
    return {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, left + operation + str(right))), "leftValue": left,
            "rightValue": right, "operator": op}


def filt(*conds):
    return {"options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose", "version": 2},
            "conditions": list(conds), "combinator": "and"}


def if_true(wf, name, pos, expr, **extra):
    """If node: output 0 when the expression is true, output 1 otherwise."""
    return wf.add(name, "n8n-nodes-base.if", 2.2, {
        "conditions": filt(condition(expr, "boolean", "true", single=True)), "looseTypeValidation": True,
        "options": {}}, pos, **extra)


def switch(wf, name, pos, left, keys, fallback=None):
    rules = [{"conditions": filt(condition(left, "string", "equals", k)), "renameOutput": True, "outputKey": k}
             for k in keys]
    options = {"fallbackOutput": "extra", "renameFallbackOutput": fallback} if fallback else {}
    return wf.add(name, "n8n-nodes-base.switch", 3.2, {"rules": {"values": rules}, "looseTypeValidation": True,
                                                       "options": options}, pos)


def email(wf, name, pos, to, subject, html, from_expr, attachments=None, **extra):
    options = {"appendAttribution": False, **({"fileAttachments": attachments} if attachments else {})}
    return wf.add(name, "n8n-nodes-base.emailSend", 2.1, {
        "operation": "send", "fromEmail": from_expr, "toEmail": to, "subject": subject,
        "emailFormat": "html", "html": html, "options": options}, pos,
        credentials=GATE_MAIL, webhookId=nid(wf.key, name + "/webhook"),
        retryOnFail=True, maxTries=3, waitBetweenTries=5000, **extra)


def respond(wf, name, pos, body_expr, code_expr, content_type="text/html; charset=utf-8", kind="text"):
    return wf.add(name, "n8n-nodes-base.respondToWebhook", 1.5, {
        "respondWith": kind, "responseBody": body_expr,
        "options": {"responseCode": code_expr, "responseHeaders": {"entries": [
            {"name": "Content-Type", "value": content_type},
            {"name": "Cache-Control", "value": "no-store"}, {"name": "X-Robots-Tag", "value": "noindex"},
            {"name": "Referrer-Policy", "value": "no-referrer"}]}}}, pos)


def webhook(wf, name, pos, path, method, response, auth=None, options=None, **extra):
    params = {"httpMethod": method, "path": path, "responseMode": response, "options": options or {}}
    kw = dict(extra)
    if auth:
        params["authentication"] = "headerAuth"
        kw["credentials"] = auth
    return wf.add(name, "n8n-nodes-base.webhook", 2.1, params, pos, webhookId=nid(wf.key, name + "/hook"), **kw)


# The decision page (one HTML page; n8n serves webhook HTML inside a sandbox, so the page has no script)
PAGE_JS = r"""
// ---- decision page
function pageHtml({ title, kicker, intro, run, contentHtml, formHtml, notice }) {
  return `<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>${esc(title)} · Code automation</title>
<style>
*{box-sizing:border-box} body{margin:0;background:${C.bg};font-family:${C.font};color:${C.ink};line-height:1.55}
.bar{background:${C.brand};color:#fff;padding:14px 24px;font-weight:600;font-size:15px}
.wrap{max-width:780px;margin:28px auto;padding:0 16px}
.card{background:${C.card};border:1px solid ${C.line};border-radius:12px;padding:28px 32px;margin-bottom:16px}
.kicker{font-size:12px;font-weight:600;letter-spacing:.6px;text-transform:uppercase;color:${C.accent};margin-bottom:6px}
h1{font-size:24px;margin:0 0 8px;font-weight:600} .intro{color:#374151;font-size:15px;margin:0 0 18px}
fieldset{border:0;padding:0;margin:0 0 18px} legend,label.field{display:block;font-weight:600;font-size:14px;margin-bottom:8px;color:#374151}
.req{color:${C.bad}} .choices{display:flex;flex-wrap:wrap;gap:10px}
.choice{display:flex;align-items:center;gap:8px;border:1px solid #d1d5db;border-radius:8px;padding:10px 16px;cursor:pointer;font-size:15px}
.choice input{accent-color:${C.accent};width:16px;height:16px}
textarea,input[type=number]{width:100%;border:1px solid #d1d5db;border-radius:8px;padding:10px 12px;font:inherit;font-size:15px;color:${C.ink}}
textarea{min-height:110px} input[type=number]{max-width:160px}
textarea:focus,input:focus{outline:2px solid ${C.accent};border-color:${C.accent}}
.hint{font-size:13px;color:${C.muted};margin-top:6px}
.lesson{border:1px solid ${C.line};border-radius:10px;padding:16px 18px;margin-bottom:14px}
.lesson h3{font-size:15px;margin:0 0 4px} .lesson .ev{font-size:13px;color:${C.muted};margin-bottom:12px}
.lesson textarea{min-height:70px}
button{font-family:inherit;background:${C.accent};color:#fff;border:0;border-radius:8px;padding:12px 24px;font-size:15px;font-weight:600;cursor:pointer}
.foot{font-size:12px;color:${C.muted};text-align:center;margin:8px 0 32px}
</style></head><body><div class="bar">Code automation</div><div class="wrap">
${notice ?? ''}
<div class="card"><div class="kicker">${esc(kicker)}</div><h1>${esc(title)}</h1><div class="intro">${intro}</div>${run ? runFacts(run) : ''}</div>
${contentHtml ? `<div class="card">${contentHtml}</div>` : ''}
${formHtml ? `<div class="card">${formHtml}</div>` : ''}
<div class="foot">Code automation framework · every decision is recorded in the run log</div></div></body></html>`;
}
const radios = (name, options, value, required) => `<div class="choices">${options.map((o) =>
  `<label class="choice"><input type="radio" name="${esc(name)}" value="${esc(o)}"${required ? ' required' : ''}${value === o ? ' checked' : ''}> ${esc(o)}</label>`).join('')}</div>`;
// Every client has its own memory: a lesson is filed for the client or for one of its projects, never for other clients.
const LESSON_LEVELS = ['client', 'project'];
const LEVEL_HINT = 'Client: used in every later run for this client. Project: filed under this project. No other client ever sees it.';
function fieldHtml(f, values) {
  const v = values?.[f.name] ?? f.value ?? '';
  const star = f.required ? ' <span class="req">*</span>' : '';
  const hint = f.hint ? `<div class="hint">${esc(f.hint)}</div>` : '';
  if (f.type === 'radio') return `<fieldset><legend>${esc(f.label)}${star}</legend>${radios(f.name, f.options, v, f.required)}${hint}</fieldset>`;
  if (f.type === 'number') return `<label class="field" for="${esc(f.name)}">${esc(f.label)}${star}</label><input type="number" min="0" step="1" id="${esc(f.name)}" name="${esc(f.name)}" value="${esc(v)}"${f.required ? ' required' : ''}>${hint}<div style="height:16px"></div>`;
  if (f.type === 'lesson') {
    const val = (k, d) => values?.[`${f.name}__${k}`] ?? d;
    return `<div class="lesson"><h3>${esc(f.name)} ${f.sensitive ? badge('Holds client data', C.warn, C.warn_soft) : ''}</h3><div class="ev">Evidence: ${esc(f.evidence || 'not given')} · Suggested level: ${esc(f.level)}</div>
<fieldset><legend>Decision <span class="req">*</span></legend>${radios(`${f.name}__decision`, ['Keep', 'Reject'], val('decision', ''), true)}</fieldset>
<label class="field" for="${esc(f.name)}__statement">Wording (edit before keeping, if needed)</label><textarea id="${esc(f.name)}__statement" name="${esc(f.name)}__statement">${esc(val('statement', f.statement))}</textarea><div style="height:12px"></div>
<fieldset><legend>Level</legend>${radios(`${f.name}__level`, LESSON_LEVELS, val('level', f.level), true)}<div class="hint">${LEVEL_HINT}</div></fieldset></div>`;
  }
  return `<label class="field" for="${esc(f.name)}">${esc(f.label)}${star}</label><textarea id="${esc(f.name)}" name="${esc(f.name)}" placeholder="${esc(f.placeholder ?? '')}"${f.required ? ' required' : ''}>${esc(v)}</textarea>${hint}<div style="height:16px"></div>`;
}
function decisionForm(q, gatePage, values) {
  return `<form method="post" action="">
<input type="hidden" name="run" value="${esc(q.run)}"><input type="hidden" name="gate" value="${esc(q.gate)}"><input type="hidden" name="token" value="${esc(q.token)}">
${gatePage.fields.map((f) => fieldHtml(f, values)).join('')}
<button type="submit">${esc(gatePage.submit ?? 'Submit')}</button></form>`;
}
const invalidPage = () => ({ code: 410, html: pageHtml({ kicker: 'Link not valid', title: 'This link can no longer be used',
  intro: 'Each decision link works once. This one was already used, or a newer email replaced it. Use the link in the latest email for this run.' }) });
const expiredPage = () => ({ code: 410, html: pageHtml({ kicker: 'Link expired', title: 'This decision link has expired',
  intro: 'The time to decide has passed, so the run was closed as expired. The person who started the run and the admins were told by email. Start a new run if the change is still needed.' }) });
// A link is valid when its token matches the one the run stored for its open gate (compared in constant time).
function sameToken(a, b) {
  a = String(a ?? ''); b = String(b ?? '');
  if (!a || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}
const linkValid = (row, q) => !!(row && row.run_id && row.pending_gate && q.gate === row.pending_gate && sameToken(q.token, row.gate_token));
// A link of a gate that expired (the run then closed and cleared its token) says so, instead of 'not valid'.
const expiredRun = (row, q) => !!(row?.status && q?.gate && row.status === `expired: ${GATE_NAMES[q.gate] ?? ''}`);
// The run's execution ended in n8n: nobody has to answer any more (CA – scheduler closes the run).
const stoppedRun = (row) => ['__STOPPED__', '__LOST__'].includes(row?.status) || !!(row?.closing && !row.finished_at);
const stoppedPage = (row, state) => ({ code: 410, html: pageHtml({ kicker: 'No longer waiting', title: 'This run is no longer waiting for a decision',
  intro: state === 'lost' ? 'The run cannot go on, because n8n no longer has it. Nothing was decided and you do not have to do anything: an admin closes the run, and its closing email then goes to the person who started it.'
    : row?.status === '__LOST__' ? 'The run could not go on in n8n, so an admin closed it. Nothing was decided and you do not have to do anything. The person who started the run got the closing email. Start a new run if the change is still needed.'
    : 'The run was stopped in n8n. Nothing was decided and you do not have to do anything. The person who started the run gets a closing email with the run report. Start a new run if the change is still needed.' }) });
const linkExpired = (row) => { const d = toDT(row?.gate_expires_at); return !!(d && d.toMillis() < Date.now()); };
""".replace("__STOPPED__", "stopped").replace("__LOST__", "closed by an admin")


# ================================================================ CA – error alert

def build_error(target):
    wf = WF("ca-error-alert", WF_ERROR, "CA – error alert", target)
    wf.add("Workflow failed", "n8n-nodes-base.errorTrigger", 1, {}, (0, 0),
           notes="The error workflow of every CA workflow (Workflow settings > Error workflow). Must be published.")
    read_settings(wf, "Read settings", (240, 0))
    runs_get(wf, "Find the run", (480, 0), "execution_id", "={{ String($('Workflow failed').first().json.execution?.id ?? 'none') }}")
    # n8n also runs the error workflow for an execution that was stopped while it was at work.
    n8n_get(wf, "How n8n ended it", (720, -200), "/executions/{{ String($('Workflow failed').first().json.execution?.id ?? 0) }}")
    if_true(wf, "Stopped in n8n?", (960, -200), "={{ !!$('Find the run').first().json.run_id && !$('Find the run').first().json.finished_at && "
            "($json.body?.status === 'canceled' || /^The execution was cancell?ed/.test($('Workflow failed').first().json.execution?.error?.message ?? '')) }}",
            notes="A run stopped in n8n did not fail: CA – scheduler closes it, with its own email and report.")
    close_run_call(wf, "Close it as stopped", (1200, -300), "={{ JSON.stringify({ run_id: $('Find the run').first().json.run_id }) }}")
    code(wf, "Compose alert", (720, 0), """
// An n8n workflow of the framework crashed. If it was running a code run, that run is closed as failed in
// ca_runs (so the record never says 'analysing' forever) and the alert names it.
const e = $('Workflow failed').first().json;
const s = $('Read settings').first().json;
const row = $('Find the run').first().json;
const open = !!(row?.run_id && !row.finished_at);
const body = callout(`<strong>${esc(e.workflow?.name)}</strong> stopped with an error.${open ? ` Run <strong>${esc(row.run_id)}</strong> was closed as failed; start it again once the cause is fixed.` : ''}`, C.bad, C.bad_soft)
  + factsTable([
    ['Workflow', esc(e.workflow?.name)],
    ['Run', open ? esc(row.run_id) : 'none'],
    ['Failed node', esc(e.execution?.lastNodeExecuted ?? 'unknown')],
    ['Error', esc(e.execution?.error?.message ?? 'unknown')],
    ['Time', esc(when($now.toISO()))],
  ]);
// The admins look into the cause, so their email has the link to the execution. The person who started the run gets the
// details of the run and what to do; when that person is an admin, the one email is enough.
const admins = adminsOf(s), to = admins.join(', ');
const [person] = open ? admins.reduce((left, a) => without(left, a), emailsOf(row.requested_by)) : [];
const submitter = !person ? null : { to: person, subject: `[${row.run_id}] The run stopped with an error · ${row.project}`, html: emailHtml({
  preheader: 'The run stopped because of an error in the automation.', kicker: 'Run stopped', title: 'The run stopped with an error',
  intro: 'The automation itself stopped with an error, so this run is closed. Nothing is wrong with your request, and there is nothing to decide. The admins got the details and look into the cause. Start a new run once they have fixed it.',
  facts: runFacts(row), body: callout(esc(e.execution?.error?.message ?? 'unknown error'), C.bad, C.bad_soft)
    + factsTable([['Stopped while', esc(row.status)], ['Step', esc(e.execution?.lastNodeExecuted ?? 'unknown')], ['Pull request', row.pr_url ? link(row.pr_url) : ''], ['Time', esc(when($now.toISO()))]]),
  cta: '', ctaNote: '', footer: runFooter(row, row.n8n_execution) }) };
return [{ json: {
  open, run_id: open ? row.run_id : '',
  reason: `The workflow ${e.workflow?.name ?? ''} stopped with an error in node ${e.execution?.lastNodeExecuted ?? 'unknown'}: ${e.execution?.error?.message ?? 'unknown'}`.slice(0, 2000),
  to: to || 'approver@code-automation.test',
  from: s.sender_email || 'code-automation@code-automation.test',
  subject: `[code-automation] Workflow failed: ${e.workflow?.name ?? 'unknown'}${open ? ' · run ' + row.run_id : ''}`,
  submitter, html: emailHtml({
    preheader: 'An n8n workflow of the framework stopped with an error.',
    kicker: 'Alert', title: 'A workflow stopped with an error', intro: 'This needs a person to look at it.',
    facts: '', body,
    cta: e.execution?.url ? button(e.execution.url, 'Open the execution') : '',
    footer: 'Sent by the code-automation framework (CA – error alert).',
  }),
} }];
""", lib=True)
    email(wf, "Email the alert", (960, 0), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}",
          "={{ $json.from }}")
    if_true(wf, "Was a run open?", (1200, 0), "={{ $('Compose alert').first().json.open }}")
    a = "$('Compose alert').first().json"
    runs_update(wf, "Close the run as failed", (1440, -80), {
        "status": "failed: workflow error", "summary": f"={{{{ {a}.reason }}}}", "pending_gate": "",
        "gate_token": "", "gate_page": "", "finished_at": "={{ $now.toISO() }}"}, run_id=f"={{{{ {a}.run_id }}}}",
        only=({"keyName": "finished_at", "condition": "isEmpty"},))
    insert(wf, "Log the failure", (1680, -80), "ca_run_events", {
        "run_id": f"={{{{ {a}.run_id }}}}", "at": "={{ $now.toISO() }}", "kind": "run finished",
        "outcome": "failed: workflow error", "actor": "n8n", "detail": f"={{{{ {a}.reason }}}}",
        "execution_id": "={{ String($('Workflow failed').first().json.execution?.id ?? '') }}"})
    if_true(wf, "Tell the submitter?", (1920, -80), f"={{{{ !!{a}.submitter }}}}",
            notes="Not when the submitter is an admin (already told) or the run has no submitter.")
    email(wf, "Email the submitter", (2160, -80), f"={{{{ {a}.submitter.to }}}}", f"={{{{ {a}.submitter.subject }}}}",
          f"={{{{ {a}.submitter.html }}}}", f"={{{{ {a}.from }}}}")
    wf.chain("Workflow failed", "Read settings", "Find the run", "How n8n ended it", "Stopped in n8n?")
    wf.link("Stopped in n8n?", "Close it as stopped", 0)
    wf.link("Stopped in n8n?", "Compose alert", 1)
    wf.chain("Compose alert", "Email the alert", "Was a run open?")
    wf.chain("Was a run open?", "Close the run as failed", "Log the failure", "Tell the submitter?", "Email the submitter")
    return wf.done({})


# ================================================================ CA – decision (the decision pages)

def build_decision(target):
    wf = WF("ca-decision", WF_DECISION, "CA – decision", target)
    wf.add("Decision link", "n8n-nodes-base.webhook", 2.1, {
        "multipleMethods": True, "httpMethod": ["GET", "POST"], "path": DECISION_PATH,
        "responseMode": "responseNode", "options": {}}, (0, 200), webhookId=nid("ca-decision", "webhook"),
        notes="GET: shows the decision page for the link in a gate email. POST: the answer. Each link carries a "
              "one-time token that the code run stored in ca_runs; it also expires with the gate.")
    runs_get(wf, "Find the run", (240, 100), "run_id", "={{ $json.query.run }}")
    runs_get(wf, "Find the run again", (240, 380), "run_id", "={{ $json.body.run }}")

    code(wf, "Show the decision page", (480, 100), onError="continueErrorOutput", lib=True, js=PAGE_JS + r"""
const q = $('Decision link').first().json.query ?? {};
const row = $('Find the run').first().json;
const state = $('Is it still there?').isExecuted ? $('Is it still there?').first().json.state : '';
if (stoppedRun(row) || ['closed', 'stopping', 'lost'].includes(state)) return [{ json: stoppedPage(row, state) }];
if (!linkValid(row, q)) return [{ json: expiredRun(row, q) ? expiredPage() : invalidPage() }];
if (linkExpired(row)) return [{ json: expiredPage() }];
const gatePage = JSON.parse(row.gate_page);
return [{ json: { code: 200, html: pageHtml({ kicker: gatePage.kicker, title: gatePage.title, intro: gatePage.intro, run: row,
  contentHtml: gatePage.content_html, formHtml: decisionForm(q, gatePage) }) } }];
""")
    code(wf, "Check the answer", (480, 380), onError="continueErrorOutput", lib=True, js=PAGE_JS + GITHUB_OUTCOME_JS + r"""
const b = $('Decision link').first().json.body ?? {};
const row = $('Find the run again').first().json;
const state = $('Is it there to answer?').isExecuted ? $('Is it there to answer?').first().json.state : '';
if (stoppedRun(row) || ['closed', 'stopping', 'lost'].includes(state)) return [{ json: { ok: false, ...stoppedPage(row, state) } }];
if (!linkValid(row, b)) return [{ json: { ok: false, ...(expiredRun(row, b) ? expiredPage() : invalidPage()) } }];
if (linkExpired(row)) return [{ json: { ok: false, ...expiredPage() } }];
const gatePage = JSON.parse(row.gate_page);
// Gate 3 of a run GitHub decides: the page records nothing itself. It asks GitHub (through the runner) where the
// pull request stands; "What GitHub says" turns the answer into the decision, or shows that it is still open.
// Test runs in the GitHub mode name GitHub's answer (simulate); without one, the pull request counts as open.
if (gatePage.github_check) {
  const since = DateTime.fromISO(String(row.pending_since));
  return [{ json: { ok: false, github: true, gate: b.gate, run_id: row.run_id, token: b.token,
    resume: String(row.resume_url).replace(/^https?:\/\/[^/]+/, 'http://127.0.0.1:5678'),
    ask: { repo: String(row.code_repo ?? '').replace(/^https:\/\/github\.com\//, '').replace(/\.git$/, ''),
      pull_number: Number(String(row.pr_url ?? '').match(/\/pull\/(\d+)/)?.[1]) || (row.mode === 'live' ? 0 : 1),
      branch: `run/${row.run_id}`, since: since.isValid ? since.toUTC().toISO() : '', ...mergeFacts(row),
      ...(row.mode === 'live' ? {} : { simulate: String(b.simulate || 'open') }) } } }];
}
const val = (k) => String(b[k] ?? '').trim();
const errors = [];
const answer = { gate: b.gate, decided_at: $now.toISO(), actor: gatePage.recipient, source: 'decision page' };
const lessons = [];
for (const f of gatePage.fields) {
  if (f.type === 'lesson') {
    const decision = val(`${f.name}__decision`), statement = val(`${f.name}__statement`), level = val(`${f.name}__level`) || f.level;
    if (!['Keep', 'Reject'].includes(decision)) errors.push(`${f.name}: choose Keep or Reject.`);
    if (decision === 'Keep' && !statement) errors.push(`${f.name}: the wording cannot be empty when you keep it.`);
    if (!LESSON_LEVELS.includes(level)) errors.push(`${f.name}: choose a level, client or project.`);
    lessons.push({ id: f.name, decision, statement, original_statement: f.statement, level, suggested_level: f.level,
      evidence: f.evidence ?? '', sensitive: !!f.sensitive, edited: decision === 'Keep' && statement !== f.statement });
    continue;
  }
  const v = val(f.name);
  const needed = f.required || (f.required_if && f.required_if.values.includes(val(f.required_if.field)));
  if (needed && !v) errors.push(`${f.label} is required${f.required_if && !f.required ? ' for this choice' : ''}.`);
  if (f.options && v && !f.options.includes(v)) errors.push(`${f.label}: choose one of the options.`);
  if (f.type === 'number' && v && !/^\d{1,5}$/.test(v)) errors.push(`${f.label}: enter a whole number.`);
  else if (f.type === 'number' && v && f.min_exclusive != null && needed && Number(v) <= f.min_exclusive) errors.push(`${f.label}: must be more than ${f.min_exclusive}.`);
  answer[f.name] = f.type === 'number' ? (v === '' ? null : Number(v)) : v;
}
if (errors.length) {
  const notice = callout(errors.map(esc).join('<br>'), C.bad, C.bad_soft);
  return [{ json: { ok: false, code: 400, html: pageHtml({ kicker: gatePage.kicker, title: gatePage.title, intro: gatePage.intro, run: row,
    contentHtml: gatePage.content_html, formHtml: decisionForm(b, gatePage, b), notice }) } }];
}
// Gate 5: the submitter's own lesson joins the kept ones and is filed the same way, also when every proposed one is rejected.
const proposed = lessons.length;
if (b.gate === 'gate5') {
  if (answer.own_lesson) {
    let n = 1;
    while (lessons.some((l) => l.id === `OWN${n}`)) n++;
    lessons.push({ id: `OWN${n}`, decision: 'Keep', statement: answer.own_lesson, original_statement: '', level: answer.own_level || 'client',
      suggested_level: '', evidence: '', sensitive: false, edited: false, added: true });
  }
  delete answer.own_lesson; delete answer.own_level;
}
if (lessons.length) answer.lessons = lessons;
// Gate 1 OCA proposals: one Add / Do not add per proposal, kept only with Approve (Request changes asks for a new draft).
const ocaFields = gatePage.fields.filter((f) => f.oca_repo);
for (const f of ocaFields) delete answer[f.name];
if (ocaFields.length && answer.decision === 'Approve')
  answer.oca = ocaFields.map((f) => ({ repo: f.oca_repo, modules: f.oca_modules ?? [], commit: f.oca_commit ?? '', added: val(f.name) === 'Add to the client' }));
const main = answer.decision ?? answer.outcome ?? '';
const kept = lessons.filter((l) => l.decision === 'Keep' && !l.added), added = lessons.length - proposed;
const PAST = { Approve: 'approved', 'Request changes': 'changes requested', Reject: 'rejected', Merged: 'merged', 'Changes requested': 'changes requested',
  'Closed without merging': 'closed without merging', Released: 'released', 'UAT failed': 'UAT failed', Retry: 'retry', 'Try again': 'try again', Stop: 'stopped', Continue: 'limit raised' };
answer.label = PAST[main] ?? (lessons.length ? `${kept.length} of ${proposed} kept${added ? `, ${added} added` : ''}` : 'answered');
const comment = answer.comment || answer.answers || '';
// The decision names the document it judged (Gate 1: the draft's version, and its Drive copy when there is one).
if (gatePage.document) answer.document = gatePage.document;
const doc = gatePage.document ? ` (${gatePage.document.kind} v${gatePage.document.version}${gatePage.document.drive_revision ? `, Drive revision ${gatePage.document.drive_revision}` : ''})` : '';
answer.record = `${answer.label} ${$now.toFormat('yyyy-MM-dd HH:mm')} by ${gatePage.recipient} (decision page)${doc}${answer.category ? ` (category: ${answer.category})` : ''}${answer.oca?.length ? ` (OCA: ${answer.oca.map((o) => `${o.repo} ${o.added ? 'added' : 'not added'}`).join(', ')})` : ''}${answer.defects != null ? ` (UAT defects: ${answer.defects})` : ''}${answer.new_limit != null && main === 'Continue' ? ` (new limit: USD ${answer.new_limit})` : ''}${comment ? ': ' + comment.replace(/\s+/g, ' ').slice(0, 300) : ''}`;
const closes = (b.gate === 'gate1' && main === 'Reject') || main === 'Closed without merging' || main === 'Stop';
// n8n calls itself: same container, internal port (the stored URL carries the public host)
const resume = String(row.resume_url).replace(/^https?:\/\/[^/]+/, 'http://127.0.0.1:5678');
return [{ json: { ok: true, answer, gate: b.gate, run_id: row.run_id, token: b.token, resume,
  done: { code: 200, html: pageHtml({ kicker: gatePage.kicker,
    title: b.gate === 'questions' ? 'Thank you, your answers are sent' : 'Thank you, your decision is recorded',
    intro: `<strong>${esc(cap(answer.label))}</strong>${comment ? ` · ${esc(comment.slice(0, 300))}` : ''}<br>`
      + (closes ? 'The run is closed. The person who started it and the admins get an email with the reason. You can close this page.'
        : 'The run continues on its own. The next email arrives when it needs you again. You can close this page.'), run: row }) } } }];
""")
    if_true(wf, "Ask GitHub first?", (600, 540), "={{ $json.github === true }}")
    wf.add("Ask GitHub", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{RUNNER}/github/pr-status", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.ask) }}", "options": {"timeout": 30000}}, (840, 600),
        credentials=CODE_RUNNER, onError="continueRegularOutput",
        notes="Check GitHub now (Gate 3 of a live run): the runner reads the pull request with the GitHub App.")
    code(wf, "What GitHub says", (1080, 600), onError="continueErrorOutput", lib=True, js=PAGE_JS + GITHUB_OUTCOME_JS + r"""
// GitHub's answer as the Gate 3 decision (merged, closed, changes requested), or the page again with what GitHub says.
const s = $('Check the answer').first().json, g = $input.first().json ?? {};
const b = $('Decision link').first().json.body ?? {};
const row = $('Find the run again').first().json;
const gatePage = JSON.parse(row.gate_page);
const pr = `pull request #${s.ask.pull_number}`;
const again = (notice) => [{ json: { ok: false, code: 200, html: pageHtml({ kicker: gatePage.kicker, title: gatePage.title,
  intro: gatePage.intro, run: row, contentHtml: gatePage.content_html, formHtml: decisionForm(b, gatePage, b), notice }) } }];
if (g.error || !g.state) {
  const why = typeof g.error === 'string' ? g.error : (g.error?.message ?? g.message ?? 'no answer');
  return again(callout(`GitHub could not be asked just now (${esc(String(why).slice(0, 300))}). Nothing was recorded. Try again in a few minutes; the run also checks GitHub by itself every 10 minutes.`, C.bad, C.bad_soft));
}
const { outcome, actor, comment, lines, label, merge_check, note } = githubOutcome(g);
if (!outcome) return again(callout(`GitHub says ${pr} is still open, with no change request since the gate opened. Nothing was recorded. Merge it, request changes or close it on GitHub, then press Check GitHub now again.`, C.warn, C.warn_soft));
const by = actor || 'unknown';
const answer = { gate: 'gate3', outcome, comment, actor: actor ? `${actor} (GitHub)` : 'GitHub', source: 'github (checked from the decision page)',
  decided_at: $now.toISO(), label, line_comments: g.review ? lines : null, ...(merge_check ? { merge_check } : {}),
  record: `${label} ${$now.toFormat('yyyy-MM-dd HH:mm')} by ${by} on GitHub, confirmed with Check GitHub now by ${gatePage.recipient}` + note
    + (lines ? ` (+${lines} line comment${lines === 1 ? '' : 's'})` : '') + (comment ? ': ' + comment.split('\n')[0].slice(0, 300) : '') };
const closes = outcome === 'Closed without merging';
return [{ json: { ok: true, answer, gate: 'gate3', run_id: s.run_id, token: s.token, resume: s.resume,
  done: { code: 200, html: pageHtml({ kicker: gatePage.kicker, title: `GitHub confirms: ${label}`,
    intro: `${esc(cap(pr))} was ${esc(label)} on GitHub by ${esc(by)}.<br>`
      + (closes ? 'The run is closed. The person who started it and the admins get an email. You can close this page.'
        : outcome === 'Changes requested' ? 'The agent now works on the requested changes. The next email arrives when it needs you again. You can close this page.'
        : 'The run continues on its own. The next email arrives when it needs you again. You can close this page.'), run: row,
    contentHtml: merge_check && !merge_check.ok ? mergeProblems(merge_check) : '' }) } } }];
""")
    if_true(wf, "Answer valid?", (720, 380), "={{ $json.ok }}")
    wf.add("Resume the run", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": "={{ $json.resume }}", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.answer) }}", "options": {"timeout": 20000}}, (960, 300),
        credentials=GATE_DECISION, onError="continueErrorOutput",
        notes="Wakes the waiting code run (its Wait node checks X-Gate-Token). A second answer finds the run no "
              "longer waiting, so nothing is decided twice.")
    a = "$('Check the answer').first().json"
    respond(wf, "Send the page", (720, 100), "={{ $json.html }}", "={{ $json.code }}")
    v = "$('Answer valid?').first().json"         # from Check the answer, or from What GitHub says
    respond(wf, "Send the confirmation", (1200, 220), f"={{{{ {v}.done.html }}}}", f"={{{{ {v}.done.code }}}}")
    respond(wf, "Send the problem", (960, 480), "={{ $json.html }}", "={{ $json.code }}")
    code(wf, "Problem page", (720, 700), lib=True, js=PAGE_JS + r"""
// Shown instead of a raw n8n error. The details stay in the n8n execution (and the error alert email).
return [{ json: { code: 500, html: pageHtml({ kicker: 'Something went wrong', title: 'Your answer could not be processed',
  intro: 'Nothing was decided. Try the link again in a few minutes. If it keeps failing, contact the automation team and quote the run number from the email.' }) } }];
""")
    respond(wf, "Send the problem page", (960, 700), "={{ $json.html }}", "={{ $json.code }}")
    wf.add("Alert the team", "n8n-nodes-base.stopAndError", 1, {
        "errorType": "errorMessage",
        "errorMessage": "={{ 'Decision page failed: ' + ($('What GitHub says').isExecuted ? $('What GitHub says').first().json.error : $('Check the answer').isExecuted ? $('Check the answer').first().json.error : $('Show the decision page').first().json.error) }}"},
        (1200, 700), notes="After the friendly page is sent: fail the execution so CA – error alert emails the team.")

    # n8n is asked about the run only for a valid link; without an answer from n8n the page works as if it was not asked.
    ask = "={{ JSON.stringify({ run_id: $json.run_id }) }}"
    for y, name, find, field in ((100, "Link valid?", "Find the run", "query"), (380, "Link valid to answer?", "Find the run again", "body")):
        code(wf, name, (360, y - 160), PAGE_JS + f"""
const row = $('{find}').first().json, q = $('Decision link').first().json.{field} ?? {{}};
return [{{ json: {{ run_id: row.run_id ?? '', ask: linkValid(row, q) && !linkExpired(row) && !stoppedRun(row) }} }}];
""", lib=True)
    if_true(wf, "Ask n8n to show it?", (480, -60), "={{ $json.ask }}")
    if_true(wf, "Ask n8n to answer it?", (480, 220), "={{ $json.ask }}")
    close_run_call(wf, "Is it still there?", (600, -120), ask,
                   notes="CA – scheduler asks n8n about the run. A run stopped in n8n is closed at once and the page says so.")
    close_run_call(wf, "Is it there to answer?", (600, 160), ask)

    # The run did not accept the answer: a double click, or it was stopped in that very moment. n8n is asked again.
    wf.add("Give the run a moment", "n8n-nodes-base.wait", 1.1, {"resume": "timeInterval", "amount": 5,
                                                                 "unit": "seconds"}, (1200, 400),
           webhookId=nid("ca-decision", "moment/webhook"))
    close_run_call(wf, "Was it stopped?", (1440, 400), f"={{{{ JSON.stringify({{ run_id: {a}.run_id }}) }}}}")
    runs_get(wf, "Look at the run again", (1680, 400), "run_id", f"={{{{ {a}.run_id }}}}")
    code(wf, "Why it was not taken", (1920, 400), lib=True, js=PAGE_JS + f"""
const row = $input.first().json, sent = {a};
const state = $('Was it stopped?').first().json.state;
if (stoppedRun(row) || ['closed', 'stopping', 'lost'].includes(state)) return [{{ json: stoppedPage(row, state) }}];
const open = !!(row?.run_id && row.pending_gate === sent.gate && sameToken(sent.token, row.gate_token) && !row.finished_at);
return [{{ json: {{ code: 409, html: pageHtml(open ? {{ kicker: 'Not recorded', title: 'Your answer could not be used just now',
    intro: 'The run did not take the answer, so nothing was decided. Open the link again in a few minutes. If it keeps failing, contact the automation team and quote the run number from the email.' }}
  : {{ kicker: 'No longer waiting', title: 'This run is no longer waiting for a decision',
    intro: 'The decision was already given (for example by a second click). Nothing was changed.' }}) }} }}];
""")
    respond(wf, "Send no longer waiting", (2160, 400), "={{ $json.html }}", "={{ $json.code }}")

    wf.link("Show the decision page", "Problem page", 1)
    wf.link("Check the answer", "Problem page", 1)
    wf.chain("Problem page", "Send the problem page", "Alert the team")
    wf.link("Decision link", "Find the run", 0)
    wf.link("Decision link", "Find the run again", 1)
    wf.chain("Find the run", "Link valid?", "Ask n8n to show it?")
    wf.link("Ask n8n to show it?", "Is it still there?", 0)
    wf.link("Ask n8n to show it?", "Show the decision page", 1)
    wf.chain("Is it still there?", "Show the decision page", "Send the page")
    wf.link("What GitHub says", "Problem page", 1)
    wf.chain("Find the run again", "Link valid to answer?", "Ask n8n to answer it?")
    wf.link("Ask n8n to answer it?", "Is it there to answer?", 0)
    wf.link("Ask n8n to answer it?", "Check the answer", 1)
    wf.chain("Is it there to answer?", "Check the answer", "Ask GitHub first?")
    wf.link("Ask GitHub first?", "Ask GitHub", 0)
    wf.link("Ask GitHub first?", "Answer valid?", 1)
    wf.chain("Ask GitHub", "What GitHub says", "Answer valid?")
    wf.link("Answer valid?", "Resume the run", 0)
    wf.link("Answer valid?", "Send the problem", 1)
    wf.link("Resume the run", "Send the confirmation", 0)
    wf.link("Resume the run", "Give the run a moment", 1)
    wf.chain("Give the run a moment", "Was it stopped?", "Look at the run again", "Why it was not taken", "Send no longer waiting")
    return wf.done({"errorWorkflow": WF_ERROR})


# ================================================================ CA – code run (Workflow A)

NEXT_STEP_JS = r"""
// THE STATE MACHINE. Every step of a run passes through here: the start, every stage result and every gate
// answer. It decides the next action (send a stage, open a gate, or finish the run), lists the events to
// append to ca_run_events, and recomputes the run's ca_runs row from its whole history, so the row can
// never drift from what happened.
const run = $('New run').first().json;
const inp = $input.first().json;
const { steps, results, decisions } = history();
const now = $now.toISO();
const stamp = $now.toFormat('yyyy-MM-dd HH:mm');
const STATUS = { analyse: 'analysing', build: 'building', review: 'reviewing', retro: 'retro', remember: 'remembering' };
const WAIT = __WAIT__;
const MAX_RETRIES = 2;            // per stage, through the retry gate
const MAX_GATE2_TRIES = 2;        // more builds after a failed Gate 2, per round (a new round: Gate 1, Gate 3 or UAT sent it)
const GATE2_AGAIN = 'Gate 2 try again';
// A round = a new attempt at the work because a person asked for something else. The rest repeats the same work.
const isRound = (cause) => !['retry', 'answers', GATE2_AGAIN].includes(cause);
const events = [];
const ev = (kind, f = {}) => events.push({ run_id: run.run_id, at: now, kind, stage: '', gate: '', outcome: '', actor: '',
  detail: '', request_id: '', session_id: '', cost_usd: 0, execution_id: run.execution_id, ...f,
  detail: String(f.detail ?? '').slice(0, 4000) });
const sendsOf = (stage, all = steps) => all.filter((s) => s.action === 'stage' && s.stage === stage);
const doneOf = (stage) => results.filter((r) => r.stage === stage && r.body?.status === 'done').at(-1)?.body;
// Agent cost so far, and the run's cost limit: ca_settings.max_run_cost_usd when the run started (0: none), or the
// higher limit the submitter set at the Cost limit gate.
const usd = (n) => Math.round((Number(n) || 0) * 100) / 100;
const spent = () => usd(results.reduce((sum, r) => sum + (Number(r.body?.cost_usd) || 0), 0));
const limitNow = () => Number(decisions.filter((d) => d.gate === 'budget' && d.answer?.decision === 'Continue').at(-1)?.answer.new_limit)
  || run.max_run_cost_usd || 0;
// Per stage: attempts, agent minutes and cost, in the order the stages ran (the run report and the Cost limit gate).
const byStage = () => stageFigures(results);
// The category picks the playbook. The requester chooses it or leaves it to the agent ('auto'); analyse reports
// what it thinks (details.category); the person who decides Gate 1 confirms or changes it. The latest of these counts.
function categoryNow() {
  const fromGate1 = decisions.filter((d) => d.gate === 'gate1' && d.answer?.category).at(-1)?.answer.category;
  if (fromGate1) return { value: fromGate1.toLowerCase(), source: 'gate1' };
  const suggested = doneOf('analyse')?.details?.category;
  if (run.category === 'auto' && __CATEGORIES__.includes(suggested?.value)) return { value: suggested.value, source: 'agent', reason: suggested.reason ?? '' };
  return { value: run.category, source: 'requester', agent: suggested };
}

// OCA: the client's OCA repositories when the run started, plus those added at Gate 1. Only these reach
// the agent and Gate 2 (client_profile.oca_repos), at the same commits in every stage; a client without OCA sends none.
const ocaNow = () => ocaReposOf(run, decisions, results);

function simulateFor(stage, attempt) {
  if (run.mode === 'live') return undefined;
  const sc = run.mode;
  if (sc === 'sim-questions' && stage === 'analyse' && attempt === 1) return 'needs_input';
  if (sc === 'sim-build-questions' && stage === 'build' && attempt === 1) return 'needs_input';
  if (sc === 'sim-gate2-fail' && stage === 'build') return 'failed';
  if (sc === 'sim-gate2-retry' && stage === 'build' && attempt === 1) return 'failed';
  if (sc === 'sim-review-retry' && stage === 'review' && attempt === 1) return 'failed';
  if (sc === 'sim-slow' && stage === 'analyse' && attempt === 1) return 'slow';
  return 'done';
}

// What a stage needs to know: the answers to its own questions, the feedback of every change request sent back
// to it (oldest first), the notes people left for the agent at any gate, and for build the analyse session to continue.
const FEEDBACK_TO = { gate1: { 'Request changes': 'analyse' }, gate3: { 'Changes requested': 'build' }, gate4: { 'UAT failed': 'build' } };
// The review and the retro get the build's change requests too: otherwise they take what people asked for after Gate 1 for
// something nobody requested.
const HEARS = { review: 'build', retro: 'build' };
const outcomeOf = (a) => a?.decision ?? a?.outcome ?? '';
// A note: a comment given with an answer that sends nothing back (Approve, Merged, Released, Retry, Try again). It goes to every
// later stage, so the agent follows what the person asked for. Feedback (a change request) goes to the stage that
// redoes the work instead, and a Gate 1 rejection ends the run.
const isNote = (d) => !!(d.answer && d.gate !== 'questions' && String(d.answer.comment ?? '').trim()
  && !FEEDBACK_TO[d.gate]?.[outcomeOf(d.answer)] && !(d.gate === 'gate1' && outcomeOf(d.answer) === 'Reject'));
const notesSoFar = () => decisions.filter(isNote).map((d) => ({ gate: d.gate, outcome: outcomeOf(d.answer) || d.answer.label || '',
  note: String(d.answer.comment).trim(), decided_by: d.answer.actor ?? '', at: d.answer.decided_at ?? d.at }));
const gate2Failing = (body) => Object.entries(body?.checks ?? {}).filter(([, c]) => !c.ok).map(([n, c]) => [n, c.summary]);
function stageInput(stage, extra = {}) {
  const input = {};
  const answers = decisions.filter((d) => d.gate === 'questions' && d.ctx?.stage === stage && d.answer).map((d) => d.answer.answers);
  if (answers.length) input.answers = answers.join('\n\n');
  const feedback = decisions.filter((d) => d.answer && FEEDBACK_TO[d.gate]?.[outcomeOf(d.answer)] === (HEARS[stage] ?? stage))
    .map((d) => ({ gate: d.gate, outcome: outcomeOf(d.answer), decided_by: d.answer.actor ?? '',
      comment: [d.answer.comment, d.answer.defects != null ? `UAT defects: ${d.answer.defects}` : ''].filter(Boolean).join(' · ') }));
  // The build goes on after a failed Gate 2: what failed goes with it (what the person wrote is a note, below).
  const failed = stage === 'build' ? gate2Failing(results.filter((r) => r.stage === 'build' && r.body?.checks).at(-1)?.body) : [];
  if (failed.length) feedback.push({ gate: 'gate2', outcome: 'Try again', decided_by: decisions.filter((d) => d.gate === 'gate2' && d.answer).at(-1)?.answer.actor ?? '',
    comment: failed.map(([name, why]) => `- ${name}: ${why}`).join('\n') });
  if (feedback.length) input.feedback = feedback;
  const notes = notesSoFar();
  if (notes.length) input.notes = notes;
  if (stage === 'build' && doneOf('analyse')?.session_id) input.resume_session = doneOf('analyse').session_id;
  const oca = ocaDecisionsOf(decisions);
  if (oca.length && ['build', 'review'].includes(stage)) input.oca_decisions = oca.map(({ commit, ...o }) => o);
  return { ...input, ...extra };
}
// A retry sends the failed attempt's input again, with any note given since (the retry gate's own note included).
function retryInput(stage) {
  const input = { ...(sendsOf(stage).at(-1)?.request?.input ?? {}) };
  const notes = notesSoFar();
  if (notes.length) input.notes = notes;
  return input;
}

// The module the run builds: the one of the last draft.
const moduleNow = () => doneOf('analyse')?.details?.module ?? '';

function toStage(stage, cause, extra) {
  const earlier = sendsOf(stage);
  const attempt = earlier.length + 1;
  const round = earlier.filter((s) => isRound(s.cause)).length + (isRound(cause) ? 1 : 0);
  if (isRound(cause) && round > run.max_rounds) {
    return toFinish('failed', { stage, over_limit: true, reason: stage === 'analyse'
      ? `The technical spec was not approved after ${run.max_rounds} rounds (max_rounds in ca_settings). Read the comments in the decisions below, clarify the specification, then start a new run.`
      : `The ${stage} stage needed more than ${run.max_rounds} rounds (max_rounds in ca_settings). Read the comments in the decisions below, then start a new run.` });
  }
  // The cost limit is checked before each stage is sent: a stage already running is never cut off (the runner
  // caps each stage on its own), but no new one starts once the run has reached its limit. Remember calls no agent, so
  // it costs nothing and never waits for money.
  const limit = limitNow();
  if (limit > 0 && spent() >= limit && stage !== 'remember') {
    return toGate('budget', { stage, cause, extra: extra ?? null, spent: spent(), limit, by_stage: byStage(),
      summary: `The run has spent USD ${spent().toFixed(2)} of its USD ${limit.toFixed(2)} cost limit, so the ${stage} stage was not started.` });
  }
  const request = { contract_version: '1', request_id: `${run.run_id}-${stage}-${attempt}`, run_id: run.run_id,
    client: run.client, project: run.project, category: categoryNow().value, priority: run.priority,
    base_branch: run.base_branch, requested_by: run.requested_by, stage,
    // only when the requester asked for a name: analyse gets that one, the later stages the one of the approved draft
    ...(run.module_name ? { module_name: stage === 'analyse' ? run.module_name : moduleNow() || run.module_name } : {}),
    client_profile: { code_repo: run.code_repo, memory_repo: run.memory_repo, system: run.system, version: run.version, edition: run.edition,
      ...(ocaNow().length ? { oca_repos: ocaWords(ocaNow()) } : {}) },
    input: cause === 'retry' ? retryInput(stage) : stageInput(stage, extra) };
  const simulate = simulateFor(stage, attempt);
  if (simulate) request.simulate = simulate;
  ev('stage sent', { stage, request_id: request.request_id, detail: `attempt ${attempt}, round ${round}, after ${cause}` });
  return { action: 'stage', stage, cause, attempt, round, request, with_documents: stage === 'analyse',
    wait_minutes: simulate === 'slow' ? 1 : WAIT[stage] };
}
function toGate(gate, ctx) {
  ev('gate opened', { gate, stage: ctx.stage ?? '', detail: ctx.summary ?? '' });
  return { action: 'gate', gate, gate_ctx: ctx, expiry_hours: run.expiry_hours };
}
function toFinish(finish, info = {}) {
  ev('run finished', { outcome: finish, stage: info.stage ?? '', gate: info.gate ?? '', detail: info.reason ?? '' });
  return { action: 'finish', finish, ...info };
}
// After the retro and Gate 5: the lessons kept and the as-built spec go to the client's memory repository, the spec also when no
// lesson is kept. Only a run with neither ends here.
const NO_LESSONS = { none: 'No lessons were proposed.', rejected: 'Every proposed lesson was rejected at Gate 5.' };
function toRemember(cause, entries, why) {
  const as_built = asBuiltOf(decisions, results);
  return entries.length || as_built ? toStage('remember', cause, { entries, ...(as_built ? { as_built } : {}) }) : toFinish('done', { reason: why });
}
// What the closing email starts with when remember filed the spec alone.
const lessonsWere = () => (sendsOf('remember').at(-1)?.request?.input?.entries ?? []).length ? ''
  : `${decisions.some((d) => d.gate === 'gate5' && d.answer) ? NO_LESSONS.rejected : NO_LESSONS.none} `;
const expiredText = (g) => `${GATE_NAMES[g] ?? g} was not answered within ${run.expiry_hours} hours, so the run was closed.`;
const checksText = (checks) => Object.entries(checks ?? {}).map(([n, c]) => `${n} ${c.ok ? 'ok' : 'FAILED'} (${c.summary})`).join('; ');

let next;
if (inp.kind === 'start') {
  ev('run started', { actor: run.requested_by, detail: `${run.mode === 'live' ? 'Live' : 'Test mode ' + run.mode}. Documents: ${run.doc_summary}${run.module_name ? `. Module name asked for: ${run.module_name}` : ''}${run.login ? `. Sent from the form, signed in to n8n as ${run.login}` : ''}` });
  next = toStage('analyse', 'intake');
} else if (inp.kind === 'stage_result') {
  const b = inp.body, st = inp.stage;
  ev('stage result', { stage: st, request_id: inp.request_id, outcome: b?.status ?? (inp.send_error ? 'refused' : 'no result'),
    cost_usd: Number(b?.cost_usd) || 0, session_id: b?.session_id ?? '',
    detail: b ? (b.error?.message ?? b.summary) : (inp.send_error ?? `No result within the wait limit (${sendsOf(st).at(-1)?.wait_minutes} minutes).`) });
  const retries = sendsOf(st).filter((s) => s.cause === 'retry').length;
  const retryOrFail = (reason, retryable) => retryable && retries < MAX_RETRIES
    ? toGate('retry', { stage: st, reason, summary: reason })
    : toFinish('failed', { stage: st, reason: reason + (retryable ? ` It already failed after ${retries} retr${retries === 1 ? 'y' : 'ies'}.` : '') });
  if (!b) {
    next = retryOrFail(inp.send_error ?? `The ${st} stage gave no result within ${sendsOf(st).at(-1)?.wait_minutes} minutes.`, inp.send_error ? inp.retryable : true);
  } else if (b.status === 'needs_input') {
    next = toGate('questions', { stage: st, questions: b.questions ?? [], summary: b.summary });
  } else if (st === 'build' && (b.status === 'failed' && b.checks || b.status === 'done')) {
    const checks = b.checks ?? {};
    const failing = gate2Failing(b);
    const passed = b.status === 'done' && Object.keys(checks).length > 0 && failing.length === 0;
    ev('gate decided', { gate: 'gate2', stage: 'build', outcome: passed ? 'passed' : 'failed', actor: 'n8n (automatic)',
      detail: Object.keys(checks).length ? checksText(checks) : 'The build reported no checks.' });
    const reason = Object.keys(checks).length ? (b.error?.message ?? b.summary) : 'The build reported no Gate 2 checks, so Gate 2 cannot pass.';
    // Every check must pass before the review. When one fails, a person decides: the agent goes on from its own work, or
    // the run stops. After MAX_GATE2_TRIES more builds in this round the run ends: more of the same would only cost money.
    const sends = sendsOf('build');
    const tries = sends.slice(sends.findLastIndex((s) => isRound(s.cause)) + 1).filter((s) => s.cause === GATE2_AGAIN).length;
    next = passed ? toStage('review', 'Gate 2 passed')
      : failing.length && tries < MAX_GATE2_TRIES
      ? toGate('gate2', { stage: 'build', summary: reason, reason, failing, checks, tries, tries_left: MAX_GATE2_TRIES - tries,
          branch: b.branch ?? '', spent: spent() })
      : toFinish('failed', { stage: 'build', gate2_failed: true, failing,
          reason: reason + (tries ? ` Gate 2 still failed after ${tries} more tries.` : '') });
  } else if (b.status === 'failed') {
    next = retryOrFail(b.error?.message ?? b.summary, b.error?.retryable === true);
  } else if (st === 'analyse') {
    const cat = categoryNow(), said = b.details?.category;
    if (said?.value) ev('category suggested', { stage: st, outcome: said.value, actor: 'agent', detail: said.reason ?? '' });
    // Each draft has a version number (v1, v2 after a change request ...), so a decision names the draft it judged.
    const ts_version = results.filter((r) => r.stage === 'analyse' && r.body?.status === 'done').length;
    next = toGate('gate1', { stage: st, summary: b.summary, ts_draft: b.details?.ts_draft ?? '', documents: b.details?.documents ?? [],
      ts_version, module: b.details?.module ?? '', module_name: b.details?.module_name ?? null,
      requirements: b.details?.requirements ?? [], requirements_problems: b.details?.requirements_problems ?? [],
      playbook: b.details?.playbook ?? [], playbook_problems: b.details?.playbook_problems ?? [],
      license: b.details?.license ?? null, license_warnings: b.details?.license_warnings ?? [], glossary: b.details?.glossary ?? null,
      category: cat.value, category_source: cat.source, category_reason: said?.reason ?? '', category_agent: said?.value ?? '',
      oca: b.details?.oca ?? null, client_oca: ocaNow() });
  } else if (st === 'review') {
    const build = doneOf('build');
    next = toGate('gate3', { stage: st, summary: b.summary, pr_url: b.pull_request?.url ?? '', branch: b.branch ?? build?.branch ?? '',
      checks: b.checks ?? build?.checks ?? {}, source: run.mode === 'live' || run.mode === 'sim-github' ? 'github' : 'page',
      oca_dependencies: b.details?.oca_dependencies ?? build?.details?.oca_dependencies ?? [], license_warnings: b.details?.license_warnings ?? [],
      playbook: b.details?.playbook ?? [], playbook_problems: b.details?.playbook_problems ?? [] });
  } else if (st === 'retro') {
    const candidates = b.memory_candidates ?? [];
    next = candidates.length ? toGate('gate5', { stage: st, summary: b.summary, candidates, spec: !!asBuiltOf(decisions, results) })
      : toRemember('retro done', [], NO_LESSONS.none);
  } else {
    // Gate 5 expired: the spec is filed all the same, then the run ends as expired.
    const g5 = decisions.filter((d) => d.gate === 'gate5').at(-1);
    next = g5 && !g5.answer ? toFinish('expired', { gate: 'gate5', reason: `${expiredText('gate5')} No lesson was kept. ${b.summary}` })
      : toFinish('done', { reason: `${lessonsWere()}${b.summary}` });
  }
} else if (inp.kind === 'decision') {
  const g = inp.gate, a = inp.answer;
  if (!a) {
    ev('gate expired', { gate: g, stage: inp.ctx?.stage ?? '', detail: `No answer within ${run.expiry_hours} hours.` });
    next = g === 'retry'
      ? toFinish('failed', { stage: inp.ctx.stage, reason: `${inp.ctx.reason} Nobody asked for a retry before the link expired.` })
      : g === 'gate2'
      ? toFinish('failed', { stage: 'build', gate2_failed: true, failing: inp.ctx.failing, reason: `${inp.ctx.reason} Nobody decided at Gate 2 before the link expired.` })
      : g === 'budget'
      ? toFinish('failed', { stage: inp.ctx.stage, cost_limit: true, reason: `${inp.ctx.summary} Nobody raised the limit before the link expired.` })
      : g === 'gate5' && asBuiltOf(decisions, results) ? toRemember('Gate 5 expired', [])
      : toFinish('expired', { gate: g, reason: expiredText(g) });
  } else {
    ev('gate decided', { gate: g, stage: inp.ctx?.stage ?? '', outcome: a.label, actor: a.actor ?? '', detail: a.comment || a.answers || '' });
    if (g === 'gate1' && a.category && a.category.toLowerCase() !== inp.ctx?.category)
      ev('category changed', { gate: g, outcome: a.category.toLowerCase(), actor: a.actor ?? '', detail: `${inp.ctx?.category ?? ''} → ${a.category.toLowerCase()}` });
    if (g === 'questions') next = toStage(inp.ctx.stage, 'answers');
    else if (g === 'gate1') {
      if (a.decision === 'Approve') {
        // A new OCA repository is the submitter's decision: added ones join ca_clients.oca_repos (the code run saves
        // them before this step) and the library fetches them; declined ones make the build use the spec's fallback.
        for (const o of a.oca ?? []) ev(o.added ? 'oca repo added' : 'oca repo declined', { gate: g, stage: 'analyse',
          outcome: `OCA/${o.repo}`, actor: a.actor ?? '',
          detail: o.added ? `Added to ${run.client}'s OCA repositories for this run and later runs${o.commit ? `, fixed at commit ${o.commit}` : ''} (modules: ${(o.modules ?? []).join(', ')}). The build may depend on them.`
            : `Not added: the build follows the spec's fallback (proposed modules: ${(o.modules ?? []).join(', ')}).` });
        next = toStage('build', 'Gate 1 approved');
      }
      else if (a.decision === 'Request changes') next = toStage('analyse', 'Gate 1 changes requested');
      else if (a.decision === 'Reject') next = toFinish('gate1_rejected', { gate: 'gate1', reason: `Rejected at Gate 1 by ${a.actor ?? 'the person who decided'}: ${a.comment}` });
      else throw new Error(`Unknown Gate 1 decision ${a.decision}`);
    }
    else if (g === 'gate3') {
      if (a.outcome === 'Merged') {
        // What GitHub shows about the merge (githubOutcome). A merge cannot be taken back here, so the run goes on, but
        // a merge nobody approved, or of another commit than Gate 2 checked, is recorded and reported, never silent.
        if (a.merge_check?.ok === false) ev('merge not verified', { gate: g, stage: 'review', outcome: 'needs attention', actor: a.actor ?? '',
          detail: a.merge_check.problems.join('; ') });
        else if (a.merge_check) ev('merge verified', { gate: g, stage: 'review', outcome: 'ok', actor: a.actor ?? '',
          detail: `Approved by ${a.merge_check.approved_by.join(', ')}; merged commit ${String(a.merge_check.commit).slice(0, 12)} is the one Gate 2 checked.` });
        next = run.gate4_enabled ? toGate('gate4', { stage: 'review', pr_url: inp.ctx.pr_url, merge_check: a.merge_check ?? null,
          person_checks: doneOf('review')?.details?.person_checks ?? null,
          summary: 'Merged; waiting for UAT and release sign-off.' }) : toStage('retro', 'Gate 3 merged');
      }
      else if (a.outcome === 'Changes requested') next = toStage('build', 'Gate 3 changes requested');
      else next = toFinish('closed', { gate: 'gate3', reason: a.comment || 'The pull request was closed without merging.' });
    } else if (g === 'gate4') next = a.outcome === 'Released' ? toStage('retro', 'Gate 4 released') : toStage('build', 'Gate 4 UAT failed');
    else if (g === 'gate5') {
      const kept = (a.lessons ?? []).filter((l) => l.decision === 'Keep');
      next = toRemember('Gate 5', kept.map((l) => ({ id: l.id, statement: l.statement, level: l.level,
        evidence: l.evidence, sensitive: l.sensitive, edited: l.edited, added: !!l.added, curator: a.actor, source_run: run.run_id })), NO_LESSONS.rejected);
    } else if (g === 'budget') {
      if (a.decision === 'Continue') {
        ev('cost limit raised', { gate: g, stage: inp.ctx.stage, actor: a.actor ?? '', outcome: `USD ${Number(a.new_limit).toFixed(2)}`,
          detail: `From USD ${Number(inp.ctx.limit).toFixed(2)}; USD ${Number(inp.ctx.spent).toFixed(2)} spent.` });
        next = toStage(inp.ctx.stage, inp.ctx.cause, inp.ctx.extra ?? undefined);
      } else next = toFinish('failed', { stage: inp.ctx.stage, cost_limit: true,
        reason: `${inp.ctx.summary} Stopped at the cost limit by ${a.actor ?? 'the person who decided'}${a.comment ? ': ' + a.comment : '.'}` });
    } else if (g === 'gate2') next = a.decision === 'Try again' ? toStage('build', GATE2_AGAIN)
      : toFinish('failed', { stage: 'build', gate2_failed: true, failing: inp.ctx.failing,
        reason: `${inp.ctx.reason} Stopped at Gate 2 by ${a.actor ?? 'the person who decided'}${a.comment ? ': ' + a.comment : '.'}` });
    else if (g === 'retry') next = a.decision === 'Retry' ? toStage(inp.ctx.stage, 'retry')
      : toFinish('failed', { stage: inp.ctx.stage, reason: `${inp.ctx.reason} Stopped at the retry gate by ${a.actor}.` });
    else throw new Error(`Unknown gate ${g}`);
  }
} else {
  throw new Error(`Next step got an unknown input: ${JSON.stringify(inp).slice(0, 200)}`);
}

// ---- the ca_runs row, recomputed from the whole history (steps so far + this one)
const all = [...steps, next];
const rounds = (stage) => sendsOf(stage, all).filter((s) => isRound(s.cause)).length;
const gateHist = (g) => decisions.filter((d) => d.gate === g)
  .map((d) => d.answer ? d.answer.record : `expired ${DateTime.fromISO(d.at).toFormat('yyyy-MM-dd HH:mm')}`).join(' | ');
// the automatic checks that count: of the last build, or of the review after it (which adds the reviewer's fixes)
const checked = results.filter((r) => ['build', 'review'].includes(r.stage) && r.body?.checks).at(-1);
const latest = (f) => results.map((r) => r.body?.[f]).filter(Boolean).at(-1) ?? '';
const reviewDone = doneOf('review');
const finishStatus = { done: 'done', closed: 'closed: not merged', expired: `expired: ${GATE_NAMES[next.gate] ?? ''}`,
  gate1_rejected: 'rejected: Gate 1',
  failed: next.gate2_failed ? 'failed: Gate 2' : next.cost_limit ? 'failed: cost limit' : `failed: ${next.stage}` }[next.finish];
// Every attempt that reached the runner, also one that gave no result: what is not known is said, not left out.
const ran = results.filter((r) => r.stage && !r.send_error);
const buildChecks = ran.filter((r) => r.stage === 'build').reduce((t, r) => addBuildChecks(t, r.body?.details?.agent_checks), '');
const row = {
  status: next.action === 'stage' ? STATUS[next.stage] : next.action === 'gate' ? `waiting: ${GATE_NAMES[next.gate]}` : finishStatus,
  stage: all.filter((s) => s.action === 'stage').at(-1)?.stage ?? 'analyse',
  category: categoryNow().value, module: moduleNow(),
  rounds_analyse: rounds('analyse'), rounds_build: rounds('build'),
  gate1: gateHist('gate1'), gate3: gateHist('gate3'), gate4: gateHist('gate4'), gate5: gateHist('gate5'),
  // the latest automatic result, then what people decided about failed ones
  gate2: [checked ? `${checked.body.status === 'done' && Object.values(checked.body.checks).every((c) => c.ok) ? 'passed' : 'failed'} ${DateTime.fromISO(checked.at).toFormat('yyyy-MM-dd HH:mm')}: ${checksText(checked.body.checks)}` : '', gateHist('gate2')].filter(Boolean).join(' | '),
  branch: latest('branch'), pr_url: reviewDone?.pull_request?.url ?? '',
  // the commit Gate 2 checked last: the build's, then the review's (which adds the reviewer's fixes). Gate 3 compares it
  // with the commit that was merged.
  commit: results.filter((r) => ['build', 'review'].includes(r.stage) && r.body?.status === 'done' && r.body.commit).at(-1)?.body.commit ?? '',
  session_id: latest('session_id'),
  summary: String(next.reason ?? next.gate_ctx?.summary ?? results.at(-1)?.body?.summary ?? '').slice(0, 4000),
  cost_usd: spent(), cost_limit_usd: limitNow(),
  cost_by_stage: byStage().map((x) => `${x.stage} ${x.cost_usd.toFixed(2)}`).join(' · '),
  agent_minutes: Math.round(byStage().reduce((m, x) => m + x.minutes, 0) * 10) / 10,
  // what the run changed in the code repo (build), newest build first; the memory repo's files are in the remember result
  files_changed: [...new Set(results.filter((r) => r.stage === 'build' && r.body?.status === 'done').flatMap((r) => r.body.files_changed ?? []))].join('\n').slice(0, 8000),
  pending_gate: '', gate_token: '', gate_page: '', resume_url: '', pending_since: null, gate_expires_at: null, reminded_at: null,
  finished_at: next.action === 'finish' ? now : null,
  oca_repos: ocaWords(ocaNow()).join(', '),
  oca_dependencies: ocaDepsOf(results).map((d) => `${d.module} (OCA/${d.repo} ${String(d.commit ?? '').slice(0, 12)})`).join(', ').slice(0, 4000),
  runner_versions: ran.reduce((t, r) => addVersion(t, r.body?.runner_version, r.stage), ''),
  build_checks: sumBuildChecks(buildChecks), build_checks_each: buildChecks,
};
return [{ json: { ...next, row, events } }];
""".replace("__WAIT__", json.dumps(STAGE_WAIT_MINUTES)).replace("__CATEGORIES__", json.dumps(CATEGORIES))

COMPOSE_GATE_JS = r"""
// What the person sees for this gate: the email, and the decision page served by "CA – decision".
const run = $('New run').first().json;
const step = $input.first().json;
const gate = step.gate, ctx = step.gate_ctx ?? {};
const tick = (ok) => ok ? `<span style="color:${C.ok};font-weight:600">Passed</span>` : `<span style="color:${C.bad};font-weight:600">Failed</span>`;
const checksTable = (checks) => dataTable(['Check', 'Result', 'Details'], Object.entries(checks ?? {}).map(([n, c]) => [esc(n.replace(/_/g, ' ')), tick(c.ok), esc(c.summary)]));
const prLink = ctx.pr_url ? link(ctx.pr_url) : 'none';
let page, primary = true;
const to = run.approver;   // the person who submitted the run (an admin for an API run without an email)
// Licences a person has to look at (the runner's sentences, adapters/odoo/licences.py). It asks nothing; "" without one.
const licenceBox = (texts, decide) => !texts.length ? '' : callout(`<strong>${texts.length === 1 ? 'A licence' : 'Licences'} to check.</strong> This is a warning, not legal advice, and it stops nothing. `
  + `The person responsible for licences should decide ${decide}<ul style="margin:8px 0 0;padding-left:20px">${texts.map((t) => `<li>${esc(t)}</li>`).join('')}</ul>`, C.warn, C.warn_soft);
if (gate === 'questions') {
  page = { kicker: `Questions from the ${ctx.stage} stage`, title: 'The agent needs your answers',
    intro: `The ${esc(ctx.stage)} stage stopped because the specification leaves these points open. Answer them and the stage runs again with your answers.`,
    content_html: `<div style="font-weight:600;margin:0 0 8px">Questions</div><ol style="margin:0;padding-left:22px">${(ctx.questions ?? []).map((q) => `<li style="margin:0 0 8px">${md(String(q).replace(/^\s*\d{1,2}[.)]\s+/, ''))}</li>`).join('')}</ol>`,
    fields: [{ name: 'answers', type: 'textarea', label: 'Your answers', required: true, placeholder: '1. ...\n2. ...', hint: 'Answer each question by its number.' }],
    submit: 'Send the answers', button: 'Answer the questions' };
} else if (gate === 'gate1') {
  const docs = (ctx.documents ?? []).map((d) => `${esc(d.kind)}: ${esc(d.name)} (${Math.round(d.bytes / 1024)} KB)`).join('<br>');
  // The category is asked only when something is open: the requester was not sure (the agent suggests one, or could
  // not), or the agent disagrees with the requester. Otherwise it is a fact on the page (Request changes can still
  // change it), and the run keeps the requester's choice.
  const undecided = !__CATEGORIES__.includes(ctx.category);
  const askCategory = ctx.category_source !== 'gate1' && (undecided || ctx.category_source === 'agent'
    || !!(ctx.category_agent && ctx.category_agent !== ctx.category));
  const catSource = undecided ? 'not decided: the requester was not sure and the agent made no suggestion'
    : ctx.category_source === 'agent' ? `suggested by the agent: ${ctx.category_reason || 'no reason given'}`
    : ctx.category_source === 'gate1' ? 'set at an earlier Gate 1'
    : ctx.category_agent && ctx.category_agent !== ctx.category
      ? `chosen by the requester, but the agent thinks it is ${cap(ctx.category_agent)}: ${ctx.category_reason || 'no reason given'}`
      : 'chosen by the requester' + (ctx.category_agent ? '; the agent agrees' : '');
  const version = Number(ctx.ts_version) || 1;
  // OCA: the client's OCA repositories (the build may depend on their modules), and any the agent proposes adding.
  // Adding one is the submitter's decision, asked per proposal with Approve; a proposal the runner could not confirm
  // for this Odoo version is shown, but cannot be added.
  const ocaRepos = ctx.oca?.repos ?? ctx.client_oca ?? [];
  const proposals = ctx.oca?.proposals ?? [];
  const addable = proposals.filter((p) => p.verified);
  const ocaHtml = !ocaRepos.length && !proposals.length ? '' : `<div style="font-weight:600;margin:16px 0 8px">OCA modules</div>`
    + factsTable([["Client's OCA repositories", ocaRepos.length
      ? ocaRepos.map((r) => `<code>OCA/${esc(r.repo)}</code>${r.commit ? ` <span style="color:${C.muted}">at ${esc(String(r.commit).slice(0, 12))}</span>` : ''}`).join('<br>')
      : 'none']])
    + (proposals.length ? `<div style="margin:12px 0 8px">The agent proposes adding ${proposals.length === 1 ? 'this OCA repository' : 'these OCA repositories'} to the client. `
        + `Adding one is a decision for the client: it is fixed at the commit shown, and its modules must then be installed in production too, at that commit. The specification works either way: without it, the build follows the fallback.</div>`
        + dataTable(['Repository', 'Modules', 'Why', 'If not added', 'Check'], proposals.map((p) => [`<code>OCA/${esc(p.repo)}</code>`,
          esc((p.modules ?? []).join(', ')), esc(p.reason ?? ''), esc(p.fallback || 'not given'),
          p.verified ? badge(`Available on ${run.version}`, C.ok, C.ok_soft) + `<br><span style="font-size:12px;color:${C.muted}">${esc(String(p.commit ?? '').slice(0, 12))}${Object.values(p.licenses ?? {}).length ? ' · ' + esc([...new Set(Object.values(p.licenses))].join(', ')) : ''}</span>`
            : badge('Cannot be added', C.bad, C.bad_soft) + `<br><span style="font-size:12px">${esc(p.problem ?? '')}</span>`]))
      : '');
  // The client's glossary (the runner's glossary.facts): one quiet line, on the first draft only, when somebody has something to do.
  const g = ctx.glossary, onGitHub = (label) => g.url ? link(g.url, label) : esc(label);
  const glossaryText = !g || version > 1 ? ''
    : g.state === 'missing' ? `None yet, so the agent asks when a word is unclear. ${onGitHub('Add one on GitHub')} for this client's later runs, or ask whoever looks after its memory repository.`
    : g.state === 'empty' ? `Not filled in yet, so the agent asks when a word is unclear. ${onGitHub('Fill it in on GitHub')} for this client's later runs, or ask whoever looks after its memory repository.`
    : (g.examples ?? []).length ? `Examples of the starter are still in it (${esc(g.examples.join(', '))}). The agent does not see them. ${onGitHub('Take them out on GitHub')}.` : '';
  // Licences: what the draft's dependencies, or a proposed OCA repository, may mean for the licence of the module. It asks nothing.
  const licenceTexts = [...(ctx.license_warnings ?? []).map((w) => w.text),
    ...addable.flatMap((p) => (p.license_warnings ?? []).map((w) => `If you add OCA/${p.repo}: ${w.text}`))];
  const licenceHtml = licenceBox(licenceTexts, 'before you approve: keep it, or request changes and name another licence for the module or ask for a design without the dependency.');
  // The customer's requirements: how many have acceptance criteria, and each one that has none or is covered only in part, with the
  // reason. Nothing for a run without a list (no specification document, or a draft from before there was a list).
  const reqs = ctx.requirements ?? [], reqProblems = ctx.requirements_problems ?? [];
  const uncovered = reqs.filter((r) => r.reason || !(r.criteria ?? []).length);
  const reqHtml = !reqs.length && !reqProblems.length ? '' : `<div style="font-weight:600;margin:16px 0 8px">Requirements of the specification</div>`
    + (reqProblems.length ? callout(`<strong>The list of requirements does not fit the draft.</strong> The agent could not correct it, so compare the draft with your document before you decide:`
        + `<ul style="margin:8px 0 0;padding-left:20px">${reqProblems.map((p) => `<li>${esc(p)}</li>`).join('')}</ul>`, C.warn, C.warn_soft) : '')
    + (reqs.length ? `<div style="margin:0 0 8px">${reqs.filter((r) => (r.criteria ?? []).length).length} of ${reqs.length} requirements have acceptance criteria. `
        + (uncovered.length ? 'Not covered, or only in part:' : 'The table at the end of the draft shows them.') + '</div>' : '')
    + (uncovered.length ? dataTable(['Requirement', 'What it asks for', 'Acceptance criteria', 'Not covered, and why'], uncovered.map((r) => [`<strong>${esc(r.id)}</strong>`, esc(r.text),
        (r.criteria ?? []).length ? esc(r.criteria.join(', ')) : badge('None', C.warn, C.warn_soft), esc(r.reason || 'no reason was given')]))
      + `<div style="font-size:13px;color:${C.muted}">The table at the end of the draft shows all of them. Request changes if one of these must be built now.</div>` : '');
  // The playbook checklist (the runner's checklist.py): how many points the design settles, and each one that does not apply or has no answer.
  // Nothing for a draft from before there was a checklist.
  const points = ctx.playbook ?? [], pointProblems = ctx.playbook_problems ?? [];
  const settled = points.filter((p) => ['answered', 'asked'].includes(p.result)), otherPoints = points.filter((p) => !settled.includes(p));
  const pointHtml = !points.length && !pointProblems.length ? '' : `<div style="font-weight:600;margin:16px 0 8px">Playbook checklist</div>`
    + (pointProblems.length ? callout(`<strong>The playbook checklist is not complete.</strong> The agent could not correct it, so look at these points before you decide:`
        + `<ul style="margin:8px 0 0;padding-left:20px">${pointProblems.map((p) => `<li>${esc(p)}</li>`).join('')}</ul>`, C.warn, C.warn_soft) : '')
    + (points.length ? `<div style="margin:0 0 8px">The design settles ${settled.length} of ${points.length} points of the playbook. The table at the end of the draft shows every answer.`
        + (otherPoints.length ? ' The others:' : '') + '</div>' : '')
    + (otherPoints.length ? dataTable(['Point', 'What to settle', 'Result', 'Reason'], otherPoints.map((p) => [`<strong>${esc(p.id)}</strong>`, esc(p.text),
        p.result === 'not_applicable' ? 'Does not apply' : badge('No answer', C.warn, C.warn_soft), esc(p.note || 'no reason was given')])) : '')
    + (askCategory && points.length ? `<div style="font-size:13px;color:${C.muted}">These points come from the playbook of the category above. If you choose another category, request changes too, so that the design answers the points of that playbook.</div>` : '');
  // The module's name, when the requester asked for one: that one, or the one a person asked for later. A module the client has is changed.
  const mn = ctx.module_name, moduleText = !mn ? '' : `<strong><code>${esc(ctx.module)}</code></strong> · `
    + (ctx.module === mn.asked ? 'the name asked for. ' : `not <code>${esc(mn.asked)}</code>, which was asked for at the start: ${esc(mn.reason || 'no reason was given')} `)
    + (mn.exists ? '<strong>The client has this module already, so this run changes it.</strong>' : 'A new module.');
  page = { kicker: 'Gate 1 · specification', title: 'Approve the technical specification',
    intro: `Check draft v${version} below and its acceptance criteria. <strong>Approve</strong> it to start the build, <strong>request changes</strong> to have the agent write a new draft, or <strong>reject</strong> it to close the run without building anything.`,
    content_html: callout(md(ctx.summary), C.accent, C.accent_soft) + '%%DRIVE%%'
      + factsTable([['Draft', `<strong>Technical spec draft v${version}</strong>`], ['Module', moduleText], ['Category', `<strong>${esc(catLabel(ctx.category))}</strong> · ${esc(catSource)}`],
        ...(ctx.license != null ? [['Licence of the module', ctx.license ? esc(ctx.license) : 'not stated in the draft']] : []), ...(docs ? [['Documents read', docs]] : []), ["Client's glossary", glossaryText]])
      + reqHtml + pointHtml + ocaHtml + licenceHtml + '<div style="height:12px"></div>' + md(ctx.ts_draft),
    fields: [{ name: 'decision', type: 'radio', label: 'Decision', options: ['Approve', 'Request changes', 'Reject'], required: true,
        hint: 'Request changes: the agent writes a new draft with your comment. Reject: the request is not needed or not right, so the run closes and the requester is told why.' },
      ...(askCategory ? [{ name: 'category', type: 'radio', label: 'Category', options: __CATEGORIES__.map(cap),
        value: undecided ? '' : cap(ctx.category), required: true,
        hint: 'Confirm the category or change it. It picks the playbook (rules, checklist and tests) the build follows.' }] : []),
      ...addable.map((p) => ({ name: `oca__${p.repo}`, type: 'radio', label: `Add OCA/${p.repo} to ${run.client_name ?? run.client}'s OCA repositories?`,
        options: ['Add to the client', 'Do not add'], required_if: { field: 'decision', values: ['Approve'] },
        oca_repo: p.repo, oca_modules: p.modules ?? [], oca_commit: p.commit ?? '',
        hint: `Required with Approve. Add: this run and every later run of the client may depend on ${(p.modules ?? []).join(', ')}, and production must install them. Do not add: the build follows the fallback.` })),
      { name: 'comment', type: 'textarea', label: 'Comment', placeholder: 'What must change, why it is rejected, or a note for the agent',
        required_if: { field: 'decision', values: ['Request changes', 'Reject'] },
        hint: 'Required for Request changes and Reject. With Approve, an optional note the agent follows while it builds. If the specification itself must change, choose Request changes instead, so the spec is updated before anything is built.' }],
    submit: 'Submit the decision', button: 'Review and decide',
    document: { kind: 'TS draft', version } };
} else if (gate === 'gate3') {
  const viaGitHub = ctx.source === 'github';
  // The review's answers to the playbook checklist (the runner's checklist.py, reviewed()): how many points the code follows, and each one that is
  // open or has no answer. Nothing for a review from before there was one.
  const points = ctx.playbook ?? [], pointProblems = ctx.playbook_problems ?? [];
  const count = (result) => points.filter((p) => p.result === result).length, toLookAt = points.filter((p) => !['followed', 'no_code'].includes(p.result));
  const pointHtml = !points.length && !pointProblems.length ? '' : `<div style="font-weight:600;margin:16px 0 8px">Playbook checklist of the review</div>`
    + (pointProblems.length ? callout(`<strong>The checklist of the review is not complete.</strong> The agent could not correct it, so look at these points in the code before you decide:`
        + `<ul style="margin:8px 0 0;padding-left:20px">${pointProblems.map((p) => `<li>${esc(p)}</li>`).join('')}</ul>`, C.warn, C.warn_soft) : '')
    + (points.length ? `<div style="margin:0 0 8px">The code follows ${count('followed')} of ${points.length} points of the playbook, and ${count('no_code')} need no code. The pull request shows every answer with its place in the code.`
        + (toLookAt.length ? ' Look at the others:' : '') + '</div>' : '')
    + (toLookAt.length ? dataTable(['Point', 'What to follow', 'Result', 'What the review says'], toLookAt.map((p) => [`<strong>${esc(p.id)}</strong>`, esc(p.text),
        badge(p.result === 'open' ? 'Open' : 'No answer', C.warn, C.warn_soft), esc(p.note || 'no reason was given')])) : '');
  page = { kicker: 'Gate 3 · pull request', title: viaGitHub ? 'The pull request is ready for peer review' : 'Review and merge the pull request',
    intro: viaGitHub
      ? 'A developer other than the requester reviews the pull request in GitHub: <strong>Approve</strong> in a review, then merge (or request changes, or close it there). A merge without an approving review, or with commits added after the checks, is reported to the admins. The run continues by itself when GitHub reports it, at the latest within about 10 minutes. To continue at once, press <strong>Check GitHub now</strong>: it reads the pull request on GitHub, and only what GitHub confirms is recorded.'
      : 'Review the change, then record what happened: merged, changes requested, or closed.',
    content_html: callout(md(ctx.summary), C.accent, C.accent_soft)
      + factsTable([['Pull request', prLink], ['Branch', `<code>${esc(ctx.branch)}</code>`]])
      + `<div style="font-weight:600;margin:16px 0 8px">Gate 2: automated checks</div>` + checksTable(ctx.checks) + pointHtml
      + ((ctx.oca_dependencies ?? []).length ? `<div style="font-weight:600;margin:16px 0 8px">OCA dependencies</div>`
        + `<div style="margin:0 0 8px;font-size:14px">Production must have these OCA modules installed, from the same commits, before this change is installed.</div>`
        + dataTable(['Module', 'Repository', 'Commit', 'Licence'], ctx.oca_dependencies.map((d) => [`<code>${esc(d.module)}</code>${d.direct ? '' : ' <span style="font-size:12px">(needed by another)</span>'}`,
          `OCA/${esc(d.repo)}`, `<code>${esc(String(d.commit ?? '').slice(0, 12))}</code>`, esc(d.license || '?')])) : '')
      + licenceBox((ctx.license_warnings ?? []).map((w) => w.text), 'before the merge: keep it, or request changes (another licence for the module, or without the dependency).'),
    fields: viaGitHub ? [] : [{ name: 'outcome', type: 'radio', label: 'Outcome', options: ['Merged', 'Changes requested', 'Closed without merging'], required: true },
      { name: 'comment', type: 'textarea', label: 'Comment', placeholder: 'What must change? (required when you ask for changes)', required_if: { field: 'outcome', values: ['Changes requested'] },
        hint: 'Required for Changes requested. With Merged, an optional note the agent reads in the next stages (for example what to remember from this change).' }],
    ...(viaGitHub ? { github_check: true } : {}),
    submit: viaGitHub ? 'Check GitHub now' : 'Record the outcome', button: viaGitHub ? 'Check GitHub now' : 'Record the outcome' };
  primary = !viaGitHub;
} else if (gate === 'gate4') {
  // What the review leaves for a person to test. null: a review from before there was such a list, so the page says nothing about it.
  const toTest = ctx.person_checks;
  const testHtml = !toTest ? '' : `<div style="font-weight:600;margin:16px 0 8px">A person must check</div>`
    + (toTest.length ? `<div style="margin:0 0 8px">The automatic checks cannot show these. Test them before you record Released:</div>`
        + `<ul style="margin:0 0 16px;padding-left:20px">${toTest.map((x) => `<li style="margin:0 0 6px">${esc(x)}</li>`).join('')}</ul>`
      : `<div style="margin:0 0 16px">The review names nothing beyond the usual UAT.</div>`);
  page = { kicker: 'Gate 4 · release', title: 'Record the UAT result and the release',
    intro: 'The pull request is merged. Once the client has tested it (UAT), record the result: released to production, or UAT failed with what must change.',
    content_html: (ctx.merge_check && !ctx.merge_check.ok ? mergeProblems(ctx.merge_check) : '') + testHtml
      + factsTable([['Pull request', prLink],
        ...(ctx.merge_check?.approved_by?.length ? [['Approved by', esc(ctx.merge_check.approved_by.join(', '))]] : []),
        ...(ctx.merge_check?.commit ? [['Merged commit', `<code>${esc(ctx.merge_check.commit.slice(0, 12))}</code>`]] : [])]),
    fields: [{ name: 'outcome', type: 'radio', label: 'Outcome', options: ['Released', 'UAT failed'], required: true },
      { name: 'defects', type: 'number', label: 'Defects found in UAT', required: true, value: '0', hint: 'Counts toward the framework metric "Defects found in UAT".' },
      { name: 'comment', type: 'textarea', label: 'Comment', placeholder: 'What failed in UAT? (required when UAT failed)', required_if: { field: 'outcome', values: ['UAT failed'] },
        hint: 'Required when UAT failed. With Released, an optional note the agent reads in the retro (for example what the client asked for).' }],
    submit: 'Record the result', button: 'Record the result' };
} else if (gate === 'gate5') {
  const lessons = (ctx.candidates ?? []).map((l) => ({ ...l, level: l.level === 'project' ? 'project' : 'client' }));
  page = { kicker: 'Gate 5 · memory', title: 'Decide what the agent remembers',
    intro: 'The agent proposes these lessons. Keep, edit or reject each one, and set its level. You can add a lesson of your own. Only the lessons you keep or add are committed to the client\'s memory repo and used in its later runs.'
      + (ctx.spec ? ' The as-built specification of this run is saved there too, whatever you decide here.' : ''),
    content_html: callout(md(ctx.summary), C.accent, C.accent_soft),
    email_html: callout(md(ctx.summary), C.accent, C.accent_soft)
      + dataTable(['Lesson', 'Level', 'Statement', 'Evidence'], lessons.map((l) => [`<strong>${esc(l.id)}</strong>${l.sensitive ? '<br>' + badge('client data', C.warn, C.warn_soft) : ''}`, esc(l.level), esc(l.statement), esc(l.evidence ?? '')])),
    fields: [...lessons.map((l) => ({ name: l.id, type: 'lesson', level: l.level, statement: l.statement, evidence: l.evidence ?? '', sensitive: !!l.sensitive })),
      { name: 'own_lesson', type: 'textarea', label: 'Add your own lesson (optional)', placeholder: 'For example a lesson the agent missed',
        hint: 'Saved to the memory repo as you write it, also when you reject every lesson above.' },
      { name: 'own_level', type: 'radio', label: 'Level of your own lesson', options: ['client', 'project'], value: 'client',
        hint: 'Only used when you add a lesson.' }],
    submit: 'Save the decisions', button: 'Review the lessons' };
} else if (gate === 'retry') {
  page = { kicker: `Retry · ${ctx.stage} stage`, title: `The ${ctx.stage} stage failed, and a retry may work`,
    intro: 'The failure looks temporary (for example a lost connection or no answer in time). Retry the stage with the same input, or stop the run.',
    content_html: callout(esc(ctx.reason), C.bad, C.bad_soft),
    fields: [{ name: 'decision', type: 'radio', label: 'Decision', options: ['Retry', 'Stop'], required: true },
      { name: 'comment', type: 'textarea', label: 'Note for the agent (optional)', placeholder: 'For example what was fixed before this retry',
        hint: 'With Retry, sent with the retried stage.' }],
    submit: 'Submit the decision', button: 'Retry or stop' };
} else if (gate === 'gate2') {
  const pushed = ctx.branch && /^https:\/\/github\.com\//.test(run.code_repo ?? '')
    ? `<a href="${esc(`${String(run.code_repo).replace(/\.git$/, '')}/tree/${ctx.branch}`)}" style="color:${C.accent}">${esc(ctx.branch)}</a>` : ctx.branch ? `<code>${esc(ctx.branch)}</code>` : 'not on GitHub: this build was not pushed';
  page = { kicker: 'Gate 2 · automated checks', title: 'The build did not pass the automated checks',
    intro: 'Nothing goes to review until every check passes. <strong>Try again</strong>: the agent goes on from its own work and gets the failed checks and your note. <strong>Stop</strong>: the run closes, and the approved specification is not built.',
    content_html: callout(esc(ctx.reason), C.bad, C.bad_soft) + checksTable(ctx.checks)
      + factsTable([['Tries left', `${ctx.tries_left} of ${ctx.tries + ctx.tries_left}`], ['Branch', pushed], ['Agent cost so far', esc(usdText(ctx.spent, run.mode))]]),
    fields: [{ name: 'decision', type: 'radio', label: 'Decision', options: ['Try again', 'Stop'], required: true,
        hint: 'A new try costs about as much as a build. If the specification itself is wrong, choose Stop and start a new run with a corrected one.' },
      { name: 'comment', type: 'textarea', label: 'Note (optional)', placeholder: 'For example how to solve a failed check, or why you stop',
        hint: 'With Try again, sent to the agent: a hint makes the next try more likely to pass. With Stop, the reason in the closing email.' }],
    submit: 'Submit the decision', button: 'Try again or stop' };
} else if (gate === 'budget') {
  const sample = run.mode !== 'live';
  const suggested = Math.ceil(Math.max(ctx.limit * 1.5, ctx.spent + 10));
  page = { kicker: 'Cost limit', title: 'The run has reached its cost limit',
    intro: `The agent has spent <strong>USD ${Number(ctx.spent).toFixed(2)}</strong> on this run, and its limit is USD ${Number(ctx.limit).toFixed(2)}. The <strong>${esc(ctx.stage)}</strong> stage has not started. Raise the limit for this run to go on, or stop the run.`,
    content_html: (sample ? callout('Test run: these are sample figures. Nothing was charged.', C.warn, C.warn_soft) : '')
      + dataTable(['Stage', 'Model', 'Attempts', 'Agent time', 'Cost'], (ctx.by_stage ?? []).map((x) => [esc(cap(x.stage)), esc(x.agent ?? '-'),
          String(x.attempts), dur(x.seconds), `USD ${Number(x.cost_usd).toFixed(2)}`]).concat([['<strong>Total</strong>', '', '', '', `<strong>USD ${Number(ctx.spent).toFixed(2)}</strong>`]]))
      + factsTable([['Next stage', esc(cap(ctx.stage))], ['Limit now', `USD ${Number(ctx.limit).toFixed(2)}`],
          ['Usual limit', run.max_run_cost_usd ? `USD ${Number(run.max_run_cost_usd).toFixed(2)} (max_run_cost_usd in ca_settings)` : 'none']]),
    fields: [{ name: 'decision', type: 'radio', label: 'Decision', options: ['Continue', 'Stop'], required: true },
      { name: 'new_limit', type: 'number', label: 'New cost limit for this run (USD)', value: String(suggested),
        required_if: { field: 'decision', values: ['Continue'] }, min_exclusive: Number(ctx.spent),
        hint: `Whole US dollars, more than the USD ${Number(ctx.spent).toFixed(2)} already spent. Applies to this run only.` },
      { name: 'comment', type: 'textarea', label: 'Comment (optional)', placeholder: 'For example why the run costs more than usual',
        hint: 'With Continue, also sent to the agent as a note.' }],
    submit: 'Submit the decision', button: 'Raise the limit or stop' };
} else {
  throw new Error(`Unknown gate ${gate}`);
}
const expires = $now.plus({ hours: run.expiry_hours });
const html = emailHtml({
  preheader: `${page.title} · ${run.project}`,
  kicker: page.kicker, title: page.title, intro: page.intro,
  facts: runFacts({ ...run, category: $('Next step').last().json.row.category }), body: page.email_html ?? page.content_html,
  cta: button('%%DECISION_LINK%%', page.button),
  ctaNote: primary
    ? `The button opens a page where you decide. The link works once and expires on ${esc(when(expires.toISO()))}.`
    : 'Only if GitHub did not report the outcome: the button records it by hand. It works once.',
  footer: runFooter(run, run.execution_url),
});
const gatePage = { gate, kicker: page.kicker, title: page.title, intro: page.intro, content_html: page.content_html,
  fields: page.fields, submit: page.submit, recipient: to, button: page.button, document: page.document ?? null,
  ...(page.github_check ? { github_check: true } : {}) };
// Gate 1's draft also goes to Google Drive when that is switched on (ca_settings.drive_enabled); "Gate with
// document" then fills %%DRIVE%% with the link, or with why the copy could not be saved.
const driveRootOk = /^[A-Za-z0-9_-]{10,200}$/.test(run.drive_root_folder_id ?? '');
const drive = gate === 'gate1' && run.drive_enabled
  ? (driveRootOk
    ? { wanted: true, root: run.drive_root_folder_id, version: page.document.version, ts_draft: ctx.ts_draft, summary: ctx.summary, category: ctx.category }
    : { wanted: false, version: page.document.version,
        problem: "drive_root_folder_id in ca_settings is not set to a Google Drive folder ID (the last part of the folder's address in the browser)." })
  : { wanted: false };
const subject = `[${run.run_id}] ${page.kicker}: ${page.title} · ${run.project}`;
// The admins see money and failures: a copy of the Cost limit, Retry and Gate 2 emails, without the button.
const copy = ['budget', 'retry', 'gate2'].includes(gate) && run.admins.length ? { to: run.admins.join(', '), subject: copySubject(subject), html: adminCopy(html, to) } : null;
return [{ json: { gate, to, status: `waiting: ${GATE_NAMES[gate]}`, expires_at: expires.toISO(), copy,
  subject, html, gate_page: JSON.stringify(gatePage), drive } }];
""".replace("__CATEGORIES__", json.dumps(CATEGORIES))

NOTICE_JS = r"""
// Information emails (no decision needed): run started, rejected at intake, and the end of a run.
const run = $('New run').first().json;
const j = $input.first().json;
const notice = j.notice ?? j.finish;
const { decisions, results } = history();
// Every decision in time order, the automatic Gate 2 included.
const entries = [
  ...decisions.map((d) => ({ gate: d.gate, at: d.answer?.decided_at ?? d.at, label: d.answer?.label ?? 'expired', by: d.answer?.actor ?? '',
    comment: [d.answer?.comment || d.answer?.answers || '',
      d.answer?.merge_check ? (d.answer.merge_check.ok ? `Approved by ${d.answer.merge_check.approved_by.join(', ')}` : `Not verified: ${d.answer.merge_check.problems.join('; ')}`) : '',
      d.answer?.defects ? `UAT defects: ${d.answer.defects}` : ''].filter(Boolean).join(' · ') })),
  ...results.filter((r) => r.stage === 'build' && r.body?.checks).map((r) => {
    const failing = Object.entries(r.body.checks).filter(([, c]) => !c.ok).map(([n]) => n.replace(/_/g, ' '));
    return { gate: 'gate2', at: r.at, label: r.body.status === 'done' && !failing.length ? 'passed' : 'failed', by: 'automatic checks',
      comment: failing.length ? `Failing: ${failing.join(', ')}` : `${Object.keys(r.body.checks).length} checks passed` };
  }),
].sort((x, y) => String(x.at).localeCompare(String(y.at)));
const decisionsHtml = entries.length
  ? `<div style="font-weight:600;margin:20px 0 8px">Decisions</div>` + dataTable(['Gate', 'Decision', 'When', 'By', 'Comment'],
      entries.map((e) => [esc(GATE_NAMES[e.gate] ?? e.gate).replace(/ /g, '&nbsp;'), esc(cap(e.label)),
        esc(when(e.at)).replace(/ /g, '&nbsp;'), esc(e.by), esc(String(e.comment).slice(0, 500))]))
  : '';
const cost = Math.round(results.reduce((s, r) => s + (Number(r.body?.cost_usd) || 0), 0) * 100) / 100;
const pr = results.filter((r) => r.stage === 'review' && r.body?.status === 'done').at(-1)?.body?.pull_request?.url;
// ---- the run report (framework: what changed, decisions made, time and token cost), for every run that ends
const finishing = !['started', 'rejected'].includes(notice);
const row = $('Next step').isExecuted ? $('Next step').last().json.row : null;
const figures = stageFigures(results);
const doneBody = (stage) => results.filter((r) => r.stage === stage && r.body?.status === 'done').at(-1)?.body;
const build = doneBody('build'), review = doneBody('review'), retroB = doneBody('retro'), rememberB = doneBody('remember');
// the latest build attempt that reported checks (a failed one too: its report shows what failed)
const lastBuild = results.filter((r) => r.stage === 'build' && r.body?.checks).at(-1)?.body;
const doneFiles = results.filter((r) => r.stage === 'build' && r.body?.status === 'done').flatMap((r) => r.body.files_changed ?? []);
const files = [...new Set(doneFiles.length ? doneFiles : (lastBuild?.files_changed ?? []))];
const lead = run.started_at ? dur(DateTime.fromISO($now.toISO()).diff(DateTime.fromISO(run.started_at), 'seconds').seconds) : '';
const agentTime = dur(figures.reduce((m, x) => m + x.seconds, 0));
const stageRows = figures.map((x) => [esc(cap(x.stage)), esc(x.agent).replace(/ /g, '&nbsp;'), String(x.attempts), dur(x.seconds), `USD ${x.cost_usd.toFixed(2)}`]);
const stageTotal = ['<strong>Total</strong>', '', String(figures.reduce((a, x) => a + x.attempts, 0)), `<strong>${agentTime}</strong>`, `<strong>USD ${cost.toFixed(2)}</strong>`];
const costHtml = figures.length
  ? `<div style="font-weight:600;margin:20px 0 8px">Time and agent cost by stage</div>` + dataTable(['Stage', 'Model', 'Attempts', 'Agent time', 'Cost'], [...stageRows, stageTotal])
    + (run.mode !== 'live' ? `<div style="font-size:12px;color:${C.muted};margin-top:6px">Test run: sample figures, nothing was charged.</div>` : '')
  : '';
const ocaDeps = ocaDepsOf(results), ocaRepos = ocaReposOf(run, decisions, results);
const ocaDepsText = ocaDeps.map((d) => `${d.module} (OCA/${d.repo} ${String(d.commit ?? '').slice(0, 12)})`).join(', ');
const STATUS_WORDS = { done: 'Done', gate1_rejected: 'Rejected at Gate 1', closed: 'Closed at Gate 3 without merging', expired: 'Expired', failed: 'Failed' };
// The as-built spec: where remember filed it in the client's memory, or why it is only in this report.
const specFile = rememberB?.details?.spec ?? '';
const specUrl = specFile && run.mode === 'live' && /^https:\/\/github\.com\//.test(run.memory_repo ?? '') && rememberB.commit
  ? `${String(run.memory_repo).replace(/\.git$/, '')}/blob/${rememberB.commit}/${specFile}` : '';
const specHtml = !retroB ? 'none: the run ended before it was written' : specFile ? (specUrl ? `<a href="${esc(specUrl)}" style="color:${C.accent}">${esc(specFile)}</a>` : `<code>${esc(specFile)}</code>`) + ' in the client\'s memory'
  : retroB.details?.ts_asbuilt ? 'only in the run report: not saved to the client\'s memory' : 'the retro wrote none';
let report = null;
if (finishing) {
  const g5 = decisions.filter((d) => d.gate === 'gate5' && d.answer).at(-1)?.answer;
  const lessons = g5?.lessons ?? [];
  // of the last build, or of the review after it (which adds the reviewer's fixes)
  const checks = Object.entries(results.filter((r) => ['build', 'review'].includes(r.stage) && r.body?.checks).at(-1)?.body.checks ?? {});
  // OCA: what the change depends on (module, repository, commit), the client's OCA repositories for this run, and the
  // Gate 1 decisions on proposed ones. Nothing for a client without OCA, so its report is as before.
  const ocaDecided = ocaDecisionsOf(decisions);
  const ocaHtml = !ocaDeps.length && !ocaRepos.length && !ocaDecided.length ? ''
    : `<h2>OCA modules</h2>` + (ocaDeps.length
      ? `<p>The change depends on these OCA modules. Production must have them installed, from the same commits, before this change is installed.</p>`
        + docTable(['Module', 'Repository', 'Commit', 'Licence', 'How'], ocaDeps.map((d) => [esc(d.module), `OCA/${esc(d.repo)}`,
          MD_DOC.code(esc(String(d.commit ?? '').slice(0, 12))), esc(d.license || '?'), d.direct ? 'direct' : 'needed by another dependency']))
      : `<p>The change depends on no OCA module.</p>`)
      + `<p>The client's OCA repositories for this run: ${ocaRepos.length ? ocaRepos.map((r) => `OCA/${esc(r.repo)}${r.commit ? ` at ${MD_DOC.code(esc(ocaShort(r.commit)))}` : ''}`).join(', ') + '. Every stage used these commits' : 'none'}.</p>`
      + (ocaDecided.length ? `<h3>Proposed at Gate 1</h3>` + docTable(['Repository', 'Modules', 'Decision', 'By'], ocaDecided.map((o) => [`OCA/${esc(o.repo)}`,
          esc(o.modules.join(', ')), o.added ? 'Added to the client' : 'Not added', esc(o.decided_by)])) : '');
  const licenceNotes = licencesOf(results);
  const licenceHtml = licenceNotes.length ? `<h2>Licences to check</h2><p>Warnings for the person responsible for licences. They are not legal advice, and they stopped nothing.</p>`
    + `<ul>${licenceNotes.map((w) => `<li>${esc(w.text)}</li>`).join('')}</ul>` : '';
  // From requirement to test: completed by the review. A run that ended before it shows what the last draft planned.
  const traced = review?.details?.traceability ?? [], planned = doneBody('analyse')?.details?.requirements ?? [];
  const codes = (names, none) => (names ?? []).length ? names.map((x) => MD_DOC.code(esc(x))).join(', ') : none;
  const traceHtml = traced.length ? `<h2>From requirement to test</h2><p>The requirements and criteria are from the approved specification, the tests from the runner's proof that they failed before the code was written, and the code from the AI review.</p>`
      + docTable(['Requirement', 'Criterion', 'Tests and code'], traced.flatMap((r) => {
        const rows = (r.criteria ?? []).map((c) => [esc(c.id), `Test: ${codes(c.tests, 'not recorded')}<br>Code: ${codes(c.code, c.met_before ? 'none needed, met before the change' : 'not named by the review')}`]);
        const about = `<b>${esc(r.id)}</b> ${esc(r.text)}` + (r.reason ? `<br><b>Not covered:</b> ${esc(r.reason)}` : '');
        return (rows.length ? rows : [['<b>None</b>', r.reason ? '-' : 'no reason was given']]).map((x, i) => [i ? `<b>${esc(r.id)}</b>` : about, ...x]);
      }))
    : planned.length ? `<h2>Requirements and acceptance criteria</h2><p>From the last specification draft. The run ended before the review, so tests and code are not listed.</p>`
      + docTable(['Requirement', 'What it asks for', 'Acceptance criteria', 'Not covered, and why'], planned.map((r) => [esc(r.id), esc(r.text), esc((r.criteria ?? []).join(', ')) || '<b>None</b>',
        esc(r.reason || ((r.criteria ?? []).length ? '' : 'no reason was given'))])) : '';
  // The review's answers to the playbook checklist, every point with its place in the code.
  const reviewed = review?.details?.playbook ?? [], reviewGaps = review?.details?.playbook_problems ?? [];
  const reviewedAs = { followed: 'Followed', no_code: 'Needs no code', open: '<b>Open</b>', missing: '<b>No answer</b>' };
  const reviewedHtml = !reviewed.length && !reviewGaps.length ? '' : `<h2>Playbook checklist of the review</h2><p>Whether the code follows each point of the playbook, as the AI review answered. The runner checked that the code it names exists.</p>`
    + (reviewGaps.length ? `<p><b>Not complete:</b></p><ul>${reviewGaps.map((p) => `<li>${esc(p)}</li>`).join('')}</ul>` : '')
    + (reviewed.length ? docTable(['Point', 'What to follow', 'Result', 'Answer and code'], reviewed.map((p) => [esc(p.id), esc(p.text), reviewedAs[p.result] ?? esc(p.result),
        (esc(p.note) || '-') + ((p.code ?? []).length ? `<br>${codes(p.code, '')}` : '')])) : '');
  // For whoever installs the change: the runner's facts about the merged module, and the release notes. In one place, near the top.
  const toDeploy = retroB?.details?.deployment ?? '', releaseNotes = retroB?.details?.release_notes ?? '';
  const deployHtml = !toDeploy && !releaseNotes ? '' : `<h2>Deployment and release notes</h2>`
    + (toDeploy ? `<p>What to do in production, read by the runner from the merged module.</p>` + docMd(toDeploy, 2) : '')
    + (releaseNotes ? `<h3>Release notes</h3>` + docMd(releaseNotes, 3) : '');
  const docBody = `<h2>Summary</h2><p>${esc(j.reason || 'Done.')}</p>` + deployHtml
    + `<h2>What changed</h2>` + (files.length ? `<ul>${files.map((f) => `<li>${MD_DOC.code(esc(f))}</li>`).join('')}</ul>` : '<p>No code was changed.</p>')
    + (checks.length ? `<h3>Gate 2: automated checks</h3>` + docTable(['Check', 'Result', 'Details'], checks.map(([k, c]) => [esc(k.replace(/_/g, ' ')), c.ok ? 'Passed' : '<b>Failed</b>', esc(c.summary)])) : '')
    + traceHtml + reviewedHtml + ocaHtml + licenceHtml
    + `<h2>Decisions</h2>` + (entries.length ? docTable(['Gate', 'Decision', 'When', 'By', 'Comment'], entries.map((e) => [esc(GATE_NAMES[e.gate] ?? e.gate), esc(cap(e.label)), esc(when(e.at)), esc(e.by), esc(String(e.comment).slice(0, 1500))])) : '<p>None.</p>')
    + `<h2>Time and agent cost</h2>` + (figures.length ? docTable(['Stage', 'Model', 'Attempts', 'Agent time', 'Cost'], [...stageRows, stageTotal]) : '<p>No stage ran.</p>')
    + (run.mode !== 'live' ? '<p style="color:#6b7280;font-size:9pt">Test run: sample results and sample cost figures, nothing was charged.</p>' : '')
    + (lessons.length ? `<h2>Lessons (Gate 5)</h2>` + docTable(['Lesson', 'Decision', 'Level', 'Statement'], lessons.map((l) => [esc(l.id), l.decision === 'Keep' ? (l.added ? 'Added' : l.edited ? 'Kept, edited' : 'Kept') : 'Rejected', esc(l.decision === 'Keep' ? l.level : ''), esc(l.statement)])) : '')
    + (review?.report ? `<h2>Review findings</h2>` + docMd(review.report, 2) : '')
    + (retroB?.details?.ts_asbuilt ? `<h2>As-built technical specification</h2>` + docMd(retroB.details.ts_asbuilt, 2) : '');
  report = { html: docHtml({ kicker: 'Run report', title: run.project, rows: [
      ['Run', esc(run.run_id)], ['Client', esc(`${run.client_name ?? run.client} (${run.client})`)], ['Category', esc(catLabel(row?.category ?? run.category))],
      ...(run.module_name ? [['Module', row?.module ? esc(row.module) + (row.module !== run.module_name ? `, instead of ${esc(run.module_name)}, which was asked for at the start` : '') : `${esc(run.module_name)}, asked for`]] : []),
      ['Outcome', `<b>${esc(STATUS_WORDS[notice] ?? row?.status ?? notice)}</b>`], ['Requested by', esc(run.requested_by || 'not given (API)')], ['Decisions by', esc(run.approver)],
      ['Started', esc(when(run.started_at))], ['Finished', esc(when($now.toISO()))], ['Lead time', esc(lead)], ['Agent time', agentTime],
      ['Agent cost', esc(usdText(cost, run.mode))], ['Pull request', pr ? `<a href="${esc(pr)}">${esc(pr)}</a>` : 'none'],
      ['Branch', esc(row?.branch || 'none')], ['Commit', esc(row?.commit || 'none')], ['Memory commit', esc(rememberB?.commit ?? 'none')], ['As-built specification', specHtml],
      ['Rounds', row ? `analyse ${row.rounds_analyse}, build ${row.rounds_build}` : ''], ...recordRows(row),
      ...(ocaRepos.length || ocaDeps.length ? [['OCA dependencies', esc(ocaDepsText || 'none')]] : [])],
    note: run.mode !== 'live' ? 'Test run: the agent was simulated.' : '', body: docBody }) };
}
const reportNote = finishing ? `<div style="font-size:13px;color:${C.muted};margin-top:16px">The full run report (what changed, the checks, every decision, time and cost${retroB?.details?.deployment ? ', what to do at deployment' : ''}${retroB?.details?.ts_asbuilt ? ', the as-built spec' : ''}${review?.report ? ', the review findings' : ''}) is attached.</div>` : '';
const docsTable = dataTable(['Kind', 'File', 'Size'], run.documents.map((d) => [esc(d.kind), esc(d.name), `${Math.max(1, Math.round(d.bytes / 1024))} KB`]));
let n;
if (notice === 'started') {
  n = { kicker: 'Run started', title: 'Your run has started',
    intro: 'The agent is analysing the specification. You get an email whenever the run needs your decision, and one when it ends.',
    body: factsTable([['Repository', `<code>${esc(String(run.code_repo).replace(/^https:\/\/github\.com\/|\.git$/g, ''))}</code>`], ['Base branch', `<code>${esc(run.base_branch)}</code>`],
      ['Module name', run.module_name ? `<code>${esc(run.module_name)}</code>${run.module_typed !== run.module_name ? `, written by you as "${esc(run.module_typed)}"` : ''}` : ''], ['Decisions by', esc(run.approver)]]) + '<div style="height:12px"></div>' + docsTable
      + `<div style="font-weight:600;margin:16px 0 8px">What happens next</div><ol style="margin:0;padding-left:22px"><li>Analyse: questions if needed, then a technical spec draft</li><li>Gate 1: you approve the spec, ask for changes or reject it</li><li>Build: tests first, then code; Gate 2 checks it automatically</li><li>Review, then Gate 3: a developer other than you approves the pull request in a GitHub review and merges it</li>${run.gate4_enabled ? '<li>Gate 4: you record the UAT result and the release</li>' : ''}<li>Retro, then Gate 5: you keep, edit or reject the lessons</li></ol>` };
} else if (notice === 'rejected') {
  n = { kicker: 'Run not started', title: 'The run could not start',
    intro: 'The request was incomplete, so nothing was sent to the agent. Fix the points below and submit the form again.',
    body: callout(run.errors.map(esc).join('<br>'), C.bad, C.bad_soft) };
} else if (notice === 'done') {
  const remembered = results.filter((r) => r.stage === 'remember' && r.body?.status === 'done').at(-1)?.body;
  const g5 = decisions.filter((d) => d.gate === 'gate5' && d.answer).at(-1)?.answer;
  const kept = (g5?.lessons ?? []).filter((l) => l.decision === 'Keep');
  n = { kicker: 'Run done', title: 'The run is complete', intro: 'Every gate is passed. Summary below.',
    body: callout(esc(j.reason || 'Done.'), C.ok, C.ok_soft) + factsTable([
      ['Pull request', pr ? link(pr) : 'none'],
      ['Files changed', files.length ? `${files.length}: ${files.slice(0, 6).map((f) => `<code>${esc(f)}</code>`).join(', ')}${files.length > 6 ? ' …' : ''}` : 'none'],
      ['Lessons kept', esc(kept.map((l) => `${l.id} (${l.level}${l.added ? ', added' : l.edited ? ', edited' : ''})`).join(', ') || 'none')],
      ...(ocaRepos.length || ocaDeps.length ? [['OCA dependencies', ocaDeps.length ? ocaDeps.map((d) => `<code>${esc(d.module)}</code> (OCA/${esc(d.repo)} <code>${esc(String(d.commit ?? '').slice(0, 12))}</code>)`).join(', ') : 'none']] : []),
      ['As-built specification', specHtml],
      ['Memory commit', esc(remembered?.commit ?? 'none')],
      ['Rounds', `analyse ${$('Next step').last().json.row.rounds_analyse}, build ${$('Next step').last().json.row.rounds_build}`],
      ['Lead time', esc(lead)],
      ['Agent cost', esc(usdText(cost, run.mode))]])
      + (retroB?.details?.release_notes ? `<div style="font-weight:600;margin:20px 0 8px">Release notes</div>` + md(retroB.details.release_notes) : '')
      + costHtml + decisionsHtml };
} else if (notice === 'gate1_rejected') {
  n = { kicker: 'Run rejected', title: 'The specification was rejected at Gate 1',
    intro: 'The specification was rejected, so nothing was built. The reason is below. Start a new run if the change is still needed in another form.',
    body: callout(esc(j.reason), C.bad, C.bad_soft) + costHtml + decisionsHtml };
} else if (notice === 'closed') {
  n = { kicker: 'Run closed', title: 'The run was closed at Gate 3',
    intro: 'The pull request was closed without merging, so the run ends here.',
    body: callout(esc(j.reason), C.warn, C.warn_soft) + costHtml + decisionsHtml };
} else if (notice === 'expired') {
  n = { kicker: 'Run expired', title: `Nobody answered ${GATE_NAMES[j.gate] ?? 'the gate'} in time`,
    intro: j.gate === 'gate5' ? 'Nobody decided about the proposed lessons in time, so none was kept. The change itself is finished: you do not have to do anything. The proposed lessons are in the Gate 5 email, if you still want to add one to the client\'s memory by hand.'
      : 'The decision link expired, so the run was closed. Start a new run if the change is still needed.',
    body: callout(esc(j.reason), C.warn, C.warn_soft) + costHtml + decisionsHtml };
} else {
  const failing = j.failing ?? [];
  n = { kicker: 'Run failed',
    title: j.gate2_failed ? 'The change failed Gate 2 (automated checks)' : j.cost_limit ? 'The run stopped at its cost limit' : `The run stopped at the ${j.stage} stage`,
    intro: j.stage === 'remember' && !j.gate2_failed && !j.cost_limit
      ? 'The change itself is finished: only the client\'s memory was not updated. The lessons and the as-built specification are in the attached run report, so nothing is lost. Do not start the run again for this: solve the reason below and add them to the client\'s memory repository by hand.'
      : 'Read the reason below before starting the run again.',
    body: callout(esc(j.reason), C.bad, C.bad_soft)
      + (failing.length ? `<div style="font-weight:600;margin:16px 0 8px">Gate 2: failing checks</div>` + dataTable(['Check', 'Details'], failing.map(([c, s]) => [esc(c.replace(/_/g, ' ')), esc(s)])) : '') + costHtml + decisionsHtml };
}
return [{ json: { notice, to: run.approver, copy_to: run.admins.join(', '), subject: `[${run.run_id}] ${n.title} · ${run.project}`, report,
  html: emailHtml({ preheader: n.title, kicker: n.kicker, title: n.title, intro: esc(n.intro),
    facts: runFacts({ ...run, category: $('Next step').isExecuted ? $('Next step').last().json.row.category : run.category }),
    body: n.body + (finishing ? '%%REPORT%%' + reportNote : ''), footer: runFooter(run, run.execution_url) }) } }];
"""


DRIVE_MULTIPART_JS = r"""
// The document for Google Drive as one multipart upload: its metadata (name, folder, app properties) and its HTML
// page, which Drive converts into a Google Doc with real headings, lists and tables.
const job = $('__JOB__').last().json;
const j = $input.first().json;
const run_folder = j.files ? j.files[0] : { id: j.id, name: j.name, webViewLink: j.webViewLink };
const boundary = `ca-${job.run_id}-${$now.toMillis()}`;
const meta = { name: job.doc.name.slice(0, 250), mimeType: 'application/vnd.google-apps.document', parents: [run_folder.id],
  description: job.doc.description, appProperties: job.doc.app };
const multipart = `--${boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n${JSON.stringify(meta)}\r\n`
  + `--${boundary}\r\nContent-Type: text/html; charset=UTF-8\r\n\r\n${job.doc.html}\r\n--${boundary}--\r\n`;
return [{ json: { run_folder, client_folder: $('__TAG__: client folder').last().json.client_folder, boundary, multipart } }];
"""

DRAFT_DOC_JS = r"""
// Gate 1's technical spec draft as a Google Drive document job (see the Drive nodes after this one).
const g = $('Compose the gate').last().json;
const run = $('New run').first().json;
const v = g.drive.version;
const body = `<h2>Summary</h2>` + docMd(g.drive.summary, 2) + docMd(g.drive.ts_draft);
const html = docHtml({ kicker: 'Technical specification draft', title: run.project, rows: [
    ['Run', esc(run.run_id)], ['Client', esc(`${run.client_name} (${run.client})`)], ['Category', esc(catLabel(g.drive.category ?? run.category))],
    ['Draft', `Version ${v}`], ['Status', 'Draft for Gate 1: not approved yet'], ['Written', esc(when($now.toISO()))], ['Requested by', esc(run.requested_by)]],
  note: 'Written by the code-automation agent from the specification documents. The person who submitted the run decides on the Gate 1 decision page; that decision names this version. Comments in this document are not read by the agent: put what must change in the decision\'s comment.',
  body });
return [{ json: { root: g.drive.root, run_id: run.run_id, project: run.project, client: run.client, client_name: run.client_name,
  doc: { name: `TS draft v${v} · ${run.run_id} · ${run.project}`, html,
    description: `Technical spec draft v${v} of run ${run.run_id} (${run.project}), written by the code-automation agent for Gate 1.`,
    app: { ca_run: run.run_id, ca_document: 'ts_draft', ca_version: String(v) } } } }];
"""

GATE_DOC_JS = r"""
// The gate as composed, with its Google Drive copy when Gate 1 has one: the link in the email and on the decision
// page, the Word file to attach, and the Drive revision the decision will name. Without Drive (switched off, or
// another gate) the gate goes out unchanged. When Drive fails the gate still goes out, saying why there is no
// copy, so a Drive problem never holds up a decision.
const g = $('Compose the gate').last().json;
const run = $('New run').first().json;
const item = $input.first();
const j = item.json ?? {};
const { ts_draft, summary, ...about } = g.drive ?? {};
const drive = { ...about, status: 'off' };
let binary;
let pageBlock = '', mailBlock = '';
if (g.drive?.problem || g.drive?.wanted) {
  const docx = item.binary?.docx;
  if (g.drive.problem || j.error || !docx) {
    drive.status = 'failed';
    drive.reason = String(g.drive.problem || (j.error ? errText(j.error) : 'Google Drive returned no Word file.')).slice(0, 500);
    pageBlock = mailBlock = callout(`<strong>The Google Drive copy of this draft could not be saved.</strong> ${drivePlain(drive.reason, !!g.drive.problem)} The full draft is below, and the automation team can see the details in the run log.`, C.warn, C.warn_soft);
  } else {
    const doc = $('Drive: save the document').last(0).json;   // 0: the success exit (the error exit also leads here)
    const folder = $('Drive: run folder').last().json;
    Object.assign(drive, { status: 'saved', file_id: doc.id, url: doc.webViewLink, revision: String(doc.version ?? ''),
      folder_url: folder.run_folder.webViewLink, client_folder_url: folder.client_folder.webViewLink,
      file_name: `${run.run_id} TS draft v${g.drive.version}.docx` });
    binary = { docx: { ...docx, fileName: drive.file_name, fileExtension: 'docx', mimeType: '__DOCX__' } };
    const links = `${link(drive.url, 'Open the document')} · ${link(drive.folder_url, 'Open the run folder')}`;
    mailBlock = callout(`<strong>Draft v${g.drive.version} is saved in the client's Google Drive folder.</strong> ${links}<br>A Word copy is attached to this email. Read and comment there if you like; record your decision on the decision page, which names this version.`, C.accent, C.accent_soft);
    pageBlock = callout(`<strong>Draft v${g.drive.version} is saved in the client's Google Drive folder.</strong> ${links}<br>A Word copy was attached to the email.`, C.accent, C.accent_soft);
  }
}
const page = JSON.parse(g.gate_page);
page.content_html = String(page.content_html ?? '').replace('%%DRIVE%%', pageBlock);
if (page.document && drive.status === 'saved') Object.assign(page.document, { drive_url: drive.url, drive_file_id: drive.file_id, drive_revision: drive.revision });
const out = { json: { ...g, drive, html: String(g.html).replace('%%DRIVE%%', mailBlock), gate_page: JSON.stringify(page) } };
if (binary) out.binary = binary;
return [out];
""".replace("__DOCX__", DOCX)

REPORT_DOC_JS = r"""
// The run report as a Google Drive document job, saved in the run's folder next to its spec drafts.
const n = $('Compose notice').last().json;
const run = $('New run').first().json;
return [{ json: { root: run.drive_root_folder_id, run_id: run.run_id, project: run.project, client: run.client, client_name: run.client_name,
  doc: { name: `Run report · ${run.run_id} · ${run.project}`, html: n.report.html,
    description: `Run report of ${run.run_id} (${run.project}): outcome, decisions, what changed, time and agent cost.`,
    app: { ca_run: run.run_id, ca_document: 'run_report' } } } }];
"""

NOTICE_DOC_JS = r"""
// The closing email with its run report: a Word copy and a link when the report is saved in Google Drive,
// otherwise the report as a web page attachment. A Drive failure is said in plain words; the email still goes.
const n = $('Compose notice').last().json;
const run = $('New run').first().json;
const item = $input.first();
const j = item.json ?? {};
if (!n.report) return [{ json: { ...n, drive: { status: 'off' } } }];
const drive = { status: 'off' };
let block = '', binary;
if (run.drive_enabled) {
  const problem = /^[A-Za-z0-9_-]{10,200}$/.test(run.drive_root_folder_id ?? '') ? ''
    : "drive_root_folder_id in ca_settings is not set to a Google Drive folder ID (the last part of the folder's address in the browser).";
  const docx = item.binary?.docx;
  if (problem || j.error || !docx) {
    drive.status = 'failed';
    drive.reason = String(problem || (j.error ? errText(j.error) : 'Google Drive returned no Word file.')).slice(0, 500);
    block = callout(`<strong>The run report could not be saved in Google Drive.</strong> ${drivePlain(drive.reason, !!problem)} It is attached to this email as a web page.`, C.warn, C.warn_soft);
  } else {
    const doc = $('Report to Drive: save the document').last(0).json;   // 0: the success exit (the error exit also leads here)
    const folder = $('Report to Drive: run folder').last().json;
    Object.assign(drive, { status: 'saved', url: doc.webViewLink, revision: String(doc.version ?? ''), folder_url: folder.run_folder.webViewLink });
    binary = { docx: { ...docx, fileName: `${run.run_id} run report.docx`, fileExtension: 'docx', mimeType: '__DOCX__' } };
    block = callout(`<strong>The run report is saved in the client's Google Drive folder.</strong> ${link(drive.url, 'Open the report')} · ${link(drive.folder_url, 'Open the run folder')}<br>A Word copy is attached to this email.`, C.accent, C.accent_soft);
  }
}
if (!binary) binary = { report: await this.helpers.prepareBinaryData(Buffer.from(n.report.html, 'utf8'), `${run.run_id} run report.html`, 'text/html') };
return [{ json: { ...n, drive, html: String(n.html).replace('%%REPORT%%', block) }, binary }];
""".replace("__DOCX__", DOCX)


def drive_call(wf, name, pos, method, url, query, body=None, raw=None, file_field=None, notes=None):
    """One Google Drive API call through n8n's HTTP Request node with the Google Drive credential. The Google Drive
    node cannot convert HTML into a Google Doc, export a Word copy or mark files with app properties, so the calls
    go to Drive's API directly, with the same credential. Errors go out of output 1 (the gate still goes out)."""
    params = {"method": method, "url": url, "authentication": "predefinedCredentialType",
              "nodeCredentialType": "googleDriveOAuth2Api", "sendQuery": True,
              "queryParameters": {"parameters": [{"name": k, "value": v} for k, v in query]},
              "options": {"timeout": 30000}}
    if body is not None:
        params.update(sendBody=True, specifyBody="json", jsonBody=body)
    if raw is not None:
        params.update(sendBody=True, contentType="raw", rawContentType=raw[0], body=raw[1])
    if file_field:
        params["options"]["response"] = {"response": {"responseFormat": "file", "outputPropertyName": file_field}}
    return wf.add(name, "n8n-nodes-base.httpRequest", 4.2, params, pos, credentials=GOOGLE_DRIVE,
                  onError="continueErrorOutput", retryOnFail=True, maxTries=2, waitBetweenTries=3000,
                  **({"notes": notes} if notes else {}))


def drive_chain(wf, tag, x, y, job, then):
    """Saves the document a job node describes ({root, run_id, project, client, client_name, doc: {name, html,
    description, app}}) in Google Drive as  <root> / <client name> (<client>) / <run id> · <project> / <doc name>,
    then downloads it as Word (binary 'docx') and goes on to `then`. Folders are found by the app properties set on
    them (ca_client, ca_run), so renaming one never makes a duplicate. Any failure also goes on to `then`, with the
    error, so a Drive problem never stops the run."""
    J = f"$('{job}').last().json"
    folder_q = ("'{parent}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false "
                "and appProperties has {{ key='{key}' and value='{value}' }}")
    search = [("fields", "files(id,name,webViewLink)"), ("supportsAllDrives", "true"),
              ("includeItemsFromAllDrives", "true"), ("pageSize", "10")]
    created = [("fields", "id,name,webViewLink"), ("supportsAllDrives", "true")]
    n = lambda s: f"{tag}: {s}"
    drive_call(wf, n("find the client folder"), (x, y), "GET", f"{DRIVE_API}/drive/v3/files",
               [("q", "={{ `" + folder_q.format(parent="${" + J + ".root}", key="ca_client", value="${" + J + ".client}") + "` }}")] + search)
    if_true(wf, n("client folder there?"), (x + 240, y), "={{ ($json.files ?? []).length > 0 }}")
    drive_call(wf, n("create the client folder"), (x + 480, y + 140), "POST", f"{DRIVE_API}/drive/v3/files", created,
               body="={{ JSON.stringify({ name: `${" + J + ".client_name} (${" + J + ".client})`, "
                    "mimeType: 'application/vnd.google-apps.folder', parents: [" + J + ".root], "
                    "appProperties: { ca_client: " + J + ".client }, "
                    "description: 'Code automation: one folder per run of this client.' }) }}")
    code(wf, n("client folder"), (x + 720, y), """
const j = $input.first().json;
return [{ json: { client_folder: j.files ? j.files[0] : { id: j.id, name: j.name, webViewLink: j.webViewLink } } }];
""")
    drive_call(wf, n("find the run folder"), (x + 960, y), "GET", f"{DRIVE_API}/drive/v3/files",
               [("q", "={{ `" + folder_q.format(parent="${$json.client_folder.id}", key="ca_run", value="${" + J + ".run_id}") + "` }}")] + search)
    if_true(wf, n("run folder there?"), (x + 1200, y), "={{ ($json.files ?? []).length > 0 }}")
    drive_call(wf, n("create the run folder"), (x + 1440, y + 140), "POST", f"{DRIVE_API}/drive/v3/files", created,
               body="={{ JSON.stringify({ name: `${" + J + ".run_id} · ${" + J + ".project}`.slice(0, 250), "
                    "mimeType: 'application/vnd.google-apps.folder', parents: [$('" + n("client folder") + "').last().json.client_folder.id], "
                    "appProperties: { ca_run: " + J + ".run_id } }) }}")
    code(wf, n("run folder"), (x + 1680, y), DRIVE_MULTIPART_JS.replace("__JOB__", job).replace("__TAG__", tag))
    drive_call(wf, n("save the document"), (x + 1920, y), "POST", f"{DRIVE_API}/upload/drive/v3/files",
               [("uploadType", "multipart"), ("supportsAllDrives", "true"), ("fields", "id,name,webViewLink,version")],
               raw=("={{ 'multipart/related; boundary=' + $json.boundary }}", "={{ $json.multipart }}"),
               notes="Uploads the document as HTML; Drive converts it into a Google Doc in the run folder.")
    drive_call(wf, n("download as Word"), (x + 2160, y), "GET",
               f"={DRIVE_API}/drive/v3/files/{{{{ $json.id }}}}/export", [("mimeType", DOCX)], file_field="docx",
               notes="The same document as a Word file, attached to the email.")
    wf.link(job, n("find the client folder"))
    wf.link(n("find the client folder"), n("client folder there?"), 0)
    wf.link(n("client folder there?"), n("client folder"), 0)
    wf.link(n("client folder there?"), n("create the client folder"), 1)
    wf.link(n("create the client folder"), n("client folder"), 0)
    wf.link(n("client folder"), n("find the run folder"), 0)
    wf.link(n("find the run folder"), n("run folder there?"), 0)
    wf.link(n("run folder there?"), n("run folder"), 0)
    wf.link(n("run folder there?"), n("create the run folder"), 1)
    wf.link(n("create the run folder"), n("run folder"), 0)
    wf.chain(n("run folder"), n("save the document"))
    wf.link(n("save the document"), n("download as Word"), 0)
    wf.link(n("download as Word"), then, 0)
    for failing in ("find the client folder", "create the client folder", "find the run folder",
                    "create the run folder", "save the document", "download as Word"):
        wf.link(n(failing), then, 1)


MODULE_HELP = ("the module's technical name in Odoo and its folder in the GitHub repository. It is hard to change after the installation. Leave it empty "
               "and the agent chooses one. The name of a module the client has already means: change that module.")
CATEGORY_AUTO_LABEL = "Not sure, let the AI suggest"   # category "auto": analyse suggests, Gate 1 confirms


def build_code_run(target):
    wf = WF("ca-code-run", WF_CODE_RUN, "CA – code run", target)
    default_mode = MODES[1][1]  # laptop only: the server form has no run mode field, so its runs are live

    wf.note("Note: how it works", (-1700, -520), (
        "## CA – code run (Workflow A)\n"
        "One execution per run, from intake to the end.\n\n"
        "1. **Intake**: the form (people) or the API (systems, tests) → `New run`.\n"
        "2. **Next step** is the state machine: it decides the next action, logs events and recomputes the "
        "ca_runs row from the run's history.\n"
        "3. **Stage**: send to the runner, wait for its call-back, back to Next step.\n"
        "4. **Gate**: email + one-time link, wait for the decision page (or GitHub), back to Next step.\n"
        "5. **Finish**: the closing email.\n\n"
        "Generated by `n8n/build_workflows.py`: change the script, not this canvas."), width=520, height=330)

    # ---- intake (form or API)
    wf.add("Intake form", "n8n-nodes-base.formTrigger", 2.6, {
        "authentication": "n8nUserAuth",
        "formTitle": "Start a code run",
        "formDescription": "Submit one specification. The agent analyses it and builds the change. Every "
                           "question and decision comes to your company email, so enter your own address.\n\n"
                           "Which category to choose:\n"
                           + "\n".join(f"<b>{c.capitalize()}</b>: {CATEGORY_HELP[c]}" for c in CATEGORIES)
                           + "\n\n<b>Module name</b>: " + MODULE_HELP,
        "formFields": {"values": [
            EMAIL_FIELD,
            {"fieldLabel": "Client", "fieldName": "client", "fieldType": "dropdown", "requiredField": True,
             "fieldOptions": {"values": [{"option": CLIENT_PLACEHOLDER}]}},
            {"fieldLabel": "Project name", "fieldName": "project", "fieldType": "text",
             "placeholder": "e.g. Credit limit check on sales orders", "requiredField": True},
            {"fieldLabel": "Module name, optional", "fieldName": "module_name", "fieldType": "text",
             "placeholder": "e.g. tm_sale_credit_limit", "requiredField": False},
            {"fieldLabel": "Category", "fieldName": "category", "fieldType": "dropdown", "requiredField": True,
             "defaultValue": "Enhancement", "fieldOptions": {"values": [{"option": c.capitalize()} for c in CATEGORIES]
                                                             + [{"option": CATEGORY_AUTO_LABEL}]}},
            {"fieldLabel": "Priority", "fieldName": "priority", "fieldType": "dropdown", "requiredField": True,
             "defaultValue": "Normal", "fieldOptions": {"values": [{"option": "Low"}, {"option": "Normal"}, {"option": "High"}]}},
            {"fieldLabel": "Functional specification (FS)", "fieldName": "fs_file", "fieldType": "file",
             "multipleFiles": False, "acceptFileTypes": ".pdf, .docx, .md, .txt", "requiredField": True},
            {"fieldLabel": "Technical specification (TS), optional", "fieldName": "ts_file", "fieldType": "file",
             "multipleFiles": False, "acceptFileTypes": ".pdf, .docx, .md, .txt", "requiredField": False},
            {"fieldLabel": "Business requirements (BRS), optional", "fieldName": "brs_file", "fieldType": "file",
             "multipleFiles": False, "acceptFileTypes": ".pdf, .docx, .md, .txt", "requiredField": False},
        ] + ([] if target == "server" else [
            {"fieldLabel": "Run mode", "fieldName": "mode", "fieldType": "dropdown", "requiredField": True,
             "defaultValue": default_mode, "fieldOptions": {"values": [{"option": label} for _, label in MODES]}},
        ])},
        "responseMode": "onReceived",
        "options": {"path": INTAKE_PATH, "buttonLabel": "Start the run", "appendAttribution": False,
                    "includeUserInOutput": True, "customCss": FORM_CSS,
                    "respondWithOptions": {"values": {"respondWith": "text", "formSubmittedText":
                                                      "Your request was received. An email with the run number "
                                                      "is on its way to the address you entered. If it does not "
                                                      "arrive in a few minutes, check the address and send the "
                                                      "form again."}}},
    }, (-1700, 0), webhookId=nid("ca-code-run", "intake/webhook"),
        notes="Only people logged in to n8n can open this form. No Form node may follow it in this workflow: "
              "that would turn it into a multi-page form and keep the requester waiting for the gates. The client "
              "list is written from ca_clients by deploy.py and by CA – clients (Add a client).")
    code(wf, "Read the form", (-1460, 0), f"""
// The submitted form as an intake request: fields plus the uploaded files (base64, for the runner).
// No base branch on the form: the run starts from the client's default branch. No run mode on the server form: live.
const item = $input.first();
const f = item.json;
const KINDS = {{ fs_file: 'FS', ts_file: 'TS', brs_file: 'BRS' }};
const MODES = {json.dumps({label: key for key, label in MODES})};
const documents = [];
for (const [key, meta] of Object.entries(item.binary ?? {{}})) {{
  const field = Object.keys(KINDS).find((k) => key === k || key.startsWith(k + '_'));
  if (!field) continue;
  const buf = await this.helpers.getBinaryDataBuffer(0, key);
  documents.push({{ kind: KINDS[field], name: meta.fileName ?? key, media_type: meta.mimeType ?? '', bytes: buf.length,
    content_base64: buf.toString('base64') }});
}}
const client = (String(f.client ?? '').match(/\\(([a-z0-9-]+)\\)$/) ?? [])[1] ?? f.client;   // 'Acme Sdn Bhd (acme)' -> acme
return [{{ json: {{ source: 'form', client, project: f.project, module_name: f.module_name ?? '',
  category: f.category === {json.dumps(CATEGORY_AUTO_LABEL)} ? 'auto' : f.category, priority: f.priority,
  base_branch: '', mode: f.mode === undefined ? 'live' : (MODES[f.mode] ?? 'invalid'), requested_by: f.email ?? '', login: f.user?.email ?? '', documents }} }}];
""")
    webhook(wf, "Intake API", (-1940, 300), INTAKE_API_PATH, "POST", "responseNode", auth=CA_API,
            notes="POST a JSON run request (see n8n/README.md). Header X-CA-Token. Used by other systems and by "
                  "the automated tests; the form is the way in for people.")
    read_settings(wf, "Read settings for the API", (-1700, 300))
    read_clients(wf, "Read clients for the API", (-1460, 300))
    # The intake checks, shared by the API path (which must answer before it joins the form path) and 'New run'.
    check_js = PEOPLE_JS + OCA_JS + MODULE_NAME_JS + f"""
function checkIntake(intake, rows, s) {{
  // rows: ca_clients. Only active clients can start runs; each run starts from its client's default branch.
  const known = Object.fromEntries((rows ?? []).filter((r) => r?.client && r.active !== false).map((r) => [r.client, r]));
  const CLIENTS = Object.keys(known).sort();
  const MODES = {json.dumps([k for k, _ in MODES])};
  const MAX = {MAX_DOC_MB} * 1000 * 1000;
  const errors = [];
  const lower = (v) => String(v ?? '').trim().toLowerCase();
  const client = lower(intake.client), category = lower(intake.category), priority = lower(intake.priority) || 'normal';
  const profile = known[client];
  // The client's OCA repositories (ca_clients.oca_repos), each with its fixed commit; the run keeps the list it started with.
  const oca_repos = ocaWords(ocaEntries(profile?.oca_repos));
  const badOca = oca_repos.filter((n) => !/^[a-z0-9][a-z0-9._-]{{0,99}}(@[0-9a-f]{{40}})?$/.test(n) || n.includes('..'));
  if (badOca.length) errors.push(`The client's OCA repositories in ca_clients are not valid names (${{badOca.join(', ')}}): an admin corrects them with the Change OCA repositories form.`);
  // The submitter decides at every gate, so the address must be right. Only an API call may leave it out: an admin decides then.
  const person = intake.source === 'api' && !String(intake.requested_by ?? '').trim() ? {{ email: '', error: '' }} : companyEmail(intake.requested_by, s);
  if (person.error) errors.push(person.error);
  const project = String(intake.project ?? '').trim(), base_branch = String(intake.base_branch ?? '').trim() || profile?.default_branch || 'main';
  if (!profile) errors.push(CLIENTS.length ? `Client must be one of: ${{CLIENTS.join(', ')}}.` : 'No client is registered yet: an admin adds one with the Add a client form.');
  if (project.length < 3 || project.length > 200) errors.push('Project name must be 3 to 200 characters.');
  const wanted = moduleName(intake.module_name);
  if (wanted.error) errors.push(wanted.error);
  if (!{json.dumps(CATEGORIES + ["auto"])}.includes(category)) errors.push('Category must be {", ".join(c.capitalize() for c in CATEGORIES)} or auto (the agent suggests one).');
  if (!['low', 'normal', 'high'].includes(priority)) errors.push('Priority must be Low, Normal or High.');
  if (!/^[A-Za-z0-9][A-Za-z0-9._\\/-]{{0,99}}$/.test(base_branch) || base_branch.includes('..')) errors.push('Base branch is not a valid branch name.');
  if (!MODES.includes(intake.mode)) errors.push('Run mode is not one of the listed modes.');
  const docs = intake.documents ?? [];
  if (!docs.some((d) => d.kind === 'FS')) errors.push('The functional specification (FS) is required.');
  if (docs.length > 4) errors.push('At most 4 documents.');
  for (const d of docs) {{
    if (!['FS', 'TS', 'BRS', 'CFD'].includes(d.kind)) errors.push(`${{d.name || 'A document'}}: kind must be FS, TS, BRS or CFD.`);
    if (!/^[^\\/\\\\:*?"<>|]{{1,200}}$/.test(d.name)) errors.push(`${{d.name || 'A document'}}: the file name is not allowed.`);
    if (!/\\.(pdf|docx|md|txt)$/i.test(d.name)) errors.push(`${{d.name}}: only .pdf, .docx, .md and .txt files are accepted.`);
    if (!d.bytes) errors.push(`${{d.name}}: the file is empty.`);
    if (d.bytes > MAX) errors.push(`${{d.name}}: larger than {MAX_DOC_MB} MB.`);
  }}
  if (new Set(docs.map((d) => d.kind)).size !== docs.length) errors.push('Each kind of document may be sent once.');
  return {{ errors, client, category, priority, project: project.slice(0, 200), module_name: wanted.name.slice(0, 100), module_typed: wanted.typed.slice(0, 100), base_branch,
    mode: MODES.includes(intake.mode) ? intake.mode : 'invalid', docs, requested_by: person.email,
    profile: {{ code_repo: profile?.code_repo ?? '', memory_repo: profile?.memory_repo ?? '', system: profile?.system ?? '',
      version: profile?.version ?? '', edition: profile?.edition ?? '', oca_repos: badOca.length ? [] : oca_repos }},
    client_name: profile?.display_name || client }};
}}
const newRunId = () => `R-${{$now.toFormat('yyyyMMdd')}}-${{$execution.id}}`;
"""
    code(wf, "Read the API request", (-1220, 300), check_js + """
// The API body as an intake request, checked here so 'Answer the API' can reply before the path joins the
// form's. (n8n refuses a form whose later nodes include a Respond to Webhook node, so the reply must stay on
// this path.) 'New run' runs the same checks again for both ways in.
const b = $('Intake API').first().json.body ?? {};
const documents = (Array.isArray(b.documents) ? b.documents : []).map((d) => {
  const content = String(d?.content_base64 ?? '');
  return { kind: String(d?.kind ?? '').toUpperCase(), name: String(d?.name ?? ''), media_type: String(d?.media_type ?? ''),
    bytes: Math.floor(content.replace(/=+$/, '').length * 3 / 4), content_base64: content };
});
const intake = { source: 'api', client: b.client, project: b.project, module_name: b.module_name ?? '', category: b.category, priority: b.priority ?? 'normal',
  base_branch: b.base_branch ?? '', mode: b.mode ?? 'live', requested_by: b.requested_by ?? '', documents };
return [{ json: { ...intake, run_id: newRunId(), errors: checkIntake(intake, $('Read clients for the API').all().map((i) => i.json), $('Read settings for the API').first().json).errors } }];
""")
    respond(wf, "Answer the API", (-980, 300), "={{ JSON.stringify($json.errors.length ? { accepted: false, errors: $json.errors } : { accepted: true, run_id: $json.run_id }) }}",
            "={{ $json.errors.length ? 400 : 202 }}", content_type="application/json", kind="text")
    read_settings(wf, "Read settings", (-1220, 0))
    read_clients(wf, "Read clients", (-980, 0))
    code(wf, "New run", (-740, 0), f"""{check_js}
// The run: one per intake. Every later node reads it with {RUN}. Checks are the same for form and API.
const intake = $('Read the form').isExecuted ? $('Read the form').first().json : $('Read the API request').first().json;
const s = $('Read settings').first().json;
const admins = adminsOf(s);
if (!admins.length) throw new Error('No admin email: run n8n/deploy.py, then set admin_emails in the ca_settings table.');
const c = checkIntake(intake, $('Read clients').all().map((i) => i.json), s);
// The submitter decides everything. Without a (valid) address, the first admin does.
const decides = c.requested_by || admins[0];
const {{ errors, client, category, priority, project, base_branch, docs }} = c;
const base = String(s.n8n_url || '').replace(/\\/$/, '');
const kb = (n) => `${{Math.max(1, Math.round(n / 1024))}} KB`;
return [{{ json: {{
  run_id: intake.run_id ?? newRunId(),
  execution_id: String($execution.id),
  source: intake.source, errors,
  client, project, category, priority, base_branch,
  module_name: c.module_name, module_typed: c.module_typed,   // the name the requester asked for (empty: the agent chooses), and as it was typed
  ...c.profile,   // the client as registered now: code_repo, memory_repo, system, version, edition, oca_repos
  mode: c.mode,
  requested_by: c.requested_by,
  login: String(intake.login ?? '').trim(),
  documents: docs,
  doc_summary: docs.map((d) => `${{d.kind}} ${{d.name}} (${{kb(d.bytes)}})`).join(', ') || 'none',
  fs_file: docs.find((d) => d.kind === 'FS')?.name ?? '',
  ts_file: docs.find((d) => d.kind === 'TS')?.name ?? '',
  approver: decides,                   // every gate; the curator (Gate 5) is the same person
  curator: decides,
  admins: without(admins, decides),    // who gets copies, without links
  sender: s.sender_email,
  n8n_url: base,
  max_rounds: Number(s.max_rounds) || 3,
  expiry_hours: Number(s.gate_expiry_hours) || 336,
  gate4_enabled: s.gate4_enabled !== false,
  max_run_cost_usd: Math.max(0, Number(s.max_run_cost_usd) || 0),
  drive_enabled: s.drive_enabled === true,
  drive_root_folder_id: String(s.drive_root_folder_id ?? '').trim(),
  client_name: c.client_name,
  execution_url: `${{base}}/workflow/${{$workflow.id}}/executions/${{$execution.id}}`,
  started_at: $now.toISO(),
}} }}];
""")
    if_true(wf, "Request complete?", (-500, 0), f"={{{{ {RUN}.errors.length === 0 }}}}")
    runs_cols = {k: f"={{{{ {RUN}.{k} }}}}" for k in ("run_id", "client", "project", "category", "priority", "mode",
                                                      "base_branch", "code_repo", "memory_repo", "system", "version",
                                                      "edition", "requested_by", "approver", "curator", "fs_file",
                                                      "ts_file", "execution_id", "started_at")} | {"module_asked": f"={{{{ {RUN}.module_name }}}}"}
    insert(wf, "Log new run", (-20, -100), "ca_runs", runs_cols | {
        "status": "analysing", "stage": "analyse", "documents": f"={{{{ {RUN}.doc_summary }}}}",
        "oca_repos": f"={{{{ ({RUN}.oca_repos ?? []).join(', ') }}}}",
        "n8n_execution": f"={{{{ {RUN}.execution_url }}}}", "rounds_analyse": "={{ 0 }}", "rounds_build": "={{ 0 }}",
        "cost_usd": "={{ 0 }}"})
    insert(wf, "Log rejected run", (-20, 120), "ca_runs", runs_cols | {
        "status": "rejected at intake", "documents": f"={{{{ {RUN}.doc_summary }}}}",
        "summary": f"={{{{ {RUN}.errors.join(' ') }}}}", "n8n_execution": f"={{{{ {RUN}.execution_url }}}}",
        "finished_at": "={{ $now.toISO() }}"})
    code(wf, "Notice: started", (220, -100), "return [{ json: { notice: 'started' } }];")
    code(wf, "Notice: rejected", (220, 120), "return [{ json: { notice: 'rejected' } }];")
    wf.chain("Intake form", "Read the form", "Read settings")
    wf.chain("Intake API", "Read settings for the API", "Read clients for the API", "Read the API request", "Answer the API", "Read settings")
    wf.chain("Read settings", "Read clients", "New run", "Request complete?")
    wf.link("Request complete?", "Log new run", 0)
    wf.link("Request complete?", "Log rejected run", 1)
    wf.link("Log new run", "Notice: started")
    wf.link("Log rejected run", "Notice: rejected")

    # ---- notices (started, rejected, and the end of a run): one template
    YN = 1100
    code(wf, "Compose notice", (460, YN), NOTICE_JS, lib=True, history=True)
    if_true(wf, "Report to Drive?", (700, YN),
            "={{ !!$json.report && " + RUN + ".drive_enabled && /^[A-Za-z0-9_-]{10,200}$/.test(" + RUN + ".drive_root_folder_id ?? '') }}",
            notes="A run that ends gets a run report. With Google Drive on, it is also saved in the run's Drive folder.")
    code(wf, "Report document", (700, YN + 380), REPORT_DOC_JS)
    drive_chain(wf, "Report to Drive", 940, YN + 380, "Report document", "Notice with document")
    code(wf, "Notice with document", (940, YN), NOTICE_DOC_JS, lib=True)
    email(wf, "Email the notice", (1180, YN), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}",
          f"={{{{ {RUN}.sender }}}}", attachments=ATTACH_ALL)
    code(wf, "Copy of the notice", (1180, YN + 200), """
// The admins' copy of every start and end email: same content and attachment, no button or link.
const n = $('Notice with document').last();
const to = $('Compose notice').last().json.copy_to;
return [{ json: { to, subject: copySubject(n.json.subject), html: to ? adminCopy(n.json.html, n.json.to) : '' }, ...(n.binary ? { binary: n.binary } : {}) }];
""", lib=True)
    if_true(wf, "Any admin to copy?", (1420, YN + 200), "={{ !!$json.to }}", notes="Not when the submitter is the only admin.")
    email(wf, "Email the notice copy", (1660, YN + 220), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}",
          f"={{{{ {RUN}.sender }}}}", attachments=ATTACH_ALL, onError="continueRegularOutput")
    if_true(wf, "Run starting?", (1420, YN), "={{ $('Compose notice').last().json.notice === 'started' }}")
    code(wf, "Start", (1660, YN - 80), "return [{ json: { kind: 'start' } }];")
    nd = "$('Notice with document').last().json.drive"
    if_true(wf, "Report in Drive?", (1660, YN + 100), f"={{{{ {nd}.status !== 'off' }}}}")
    insert(wf, "Log the report", (1900, YN + 100), "ca_run_events", {
        "run_id": f"={{{{ {RUN}.run_id }}}}", "at": "={{ $now.toISO() }}",
        "kind": f"={{{{ {nd}.status === 'saved' ? 'document saved' : 'document not saved' }}}}",
        "outcome": "Run report", "actor": "Google Drive",
        "detail": f"={{{{ {nd}.status === 'saved' ? {nd}.url + ' (Drive revision ' + {nd}.revision + ')' : {nd}.reason }}}}",
        "execution_id": f"={{{{ {RUN}.execution_id }}}}"})
    if_true(wf, "Report saved?", (2140, YN + 100), f"={{{{ {nd}.status === 'saved' }}}}")
    runs_update(wf, "Save the report folder", (2380, YN + 60), {"drive_folder": f"={{{{ {nd}.folder_url }}}}"})
    wf.link("Notice: started", "Compose notice")
    wf.link("Notice: rejected", "Compose notice")
    wf.chain("Compose notice", "Report to Drive?")
    wf.link("Report to Drive?", "Report document", 0)
    wf.link("Report to Drive?", "Notice with document", 1)
    wf.chain("Notice with document", "Email the notice", "Copy of the notice", "Any admin to copy?")
    wf.link("Any admin to copy?", "Email the notice copy", 0)
    wf.link("Any admin to copy?", "Run starting?", 1)
    wf.link("Email the notice copy", "Run starting?")
    wf.link("Run starting?", "Start", 0)
    wf.link("Run starting?", "Report in Drive?", 1)
    wf.link("Report in Drive?", "Log the report", 0)
    wf.chain("Log the report", "Report saved?")
    wf.link("Report saved?", "Save the report folder", 0)

    # ---- the state machine
    Y = 500
    code(wf, "Next step", (220, Y), NEXT_STEP_JS, lib=True, history=True,
         notes="The state machine (see the note). Throws on an impossible input, so CA – error alert closes the run.")
    runs_update(wf, "Save the run", (460, Y), {c: f"={{{{ $('Next step').last().json.row.{c} }}}}" for c in STATE_COLUMNS},
                only=NOT_STOPPED, notes="The run's row, recomputed from its whole history at every step.")
    code(wf, "Events", (700, Y), "return $('Next step').last().json.events.map((e) => ({ json: e }));")
    insert_events(wf, "Log the events", (940, Y))
    code(wf, "Continue", (1180, Y), """
// The step the machine took (without the row and events, which are saved). Its runs are the run's history.
const { row, events, ...step } = $('Next step').last().json;
return [{ json: step }];
""")
    switch(wf, "Route", (1420, Y), "={{ $json.action }}", ["stage", "gate", "finish"])
    wf.link("Start", "Next step")
    wf.chain("Next step", "Save the run", "Events", "Log the events", "Continue", "Route")
    wf.link("Route", "Compose notice", 2)

    # ---- a stage: send it, wait for the runner's call-back
    YS = 200
    wf.add("Send the stage", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": RUNNER_URL, "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify({ ...$json.request, resume_url: $execution.resumeUrl, "
                    "...($json.with_documents ? { documents: " + RUN + ".documents.map((d) => ({ kind: d.kind, "
                    "name: d.name, media_type: d.media_type, content_base64: d.content_base64 })) } : {}) }) }}",
        "options": {"timeout": 60000}}, (1660, YS), credentials=CODE_RUNNER, retryOnFail=True, maxTries=3,
        waitBetweenTries=5000, onError="continueErrorOutput",
        notes="Starts the stage on the runner (202 at once). Retrying is safe: the same request_id never starts a "
              "second job. Spec documents travel with every analyse request.")
    # Both waits (stage and decision) end at a fixed time, and the node after them checks that time: n8n (2.48.4 and
    # 3.7.4, wait-tracker.js) does not cancel the timer of a wait that was answered just before its limit, and that timer
    # then wakes the run's next wait far too early. A run woken early, with no answer, goes back to waiting.
    code(wf, "Set the time limit", (1900, YS), """
// From now, or from the moment the stage left the runner's queue ("Still working?" sends count_from).
const from = $input.first().json.count_from;
return [{ json: { wait_until: (from ? DateTime.fromISO(from) : $now).plus({ minutes: $('Continue').last().json.wait_minutes }).toISO() } }];
""", notes="When the stage counts as 'no result': its time limit + call-back retries, from now or from its start.")
    wf.add("Wait for the stage", "n8n-nodes-base.wait", 1.1, {
        "resume": "webhook", "httpMethod": "POST", "incomingAuthentication": "headerAuth",
        "limitWaitTime": True, "limitType": "atSpecifiedTime",
        "maxDateAndTime": "={{ $('Set the time limit').last().json.wait_until }}", "options": {}},
        (2140, YS), webhookId=nid("ca-code-run", "stage/webhook"), credentials=CODE_RUNNER,
        notes="Woken by the runner's result (X-Runner-Token checked). Past the time limit the stage counts as "
              "'no result' and the retry gate opens.")
    code(wf, "Stage result", (2380, YS), """
// The runner's answer to the stage just sent, or why there is none: refused, unreachable, or no call-back
// in time. The wait goes on (keep_waiting) after a late call-back of an earlier attempt, and when n8n woke the run
// before the time limit without an answer.
const step = $('Continue').last().json;
const j = $input.first().json;
const out = { kind: 'stage_result', stage: step.stage, request_id: step.request.request_id, at: $now.toISO(),
  body: null, send_error: null, retryable: false, keep_waiting: false, no_answer: false };
if (j.body && typeof j.body === 'object' && j.body.request_id) {
  if (j.body.request_id !== step.request.request_id) out.keep_waiting = true;
  else out.body = j.body;
} else if (j.error) {
  const msg = typeof j.error === 'string' ? j.error : (j.error.message ?? JSON.stringify(j.error));
  const code = Number((String(msg).match(/\\b([45]\\d\\d)\\b/) ?? [])[1]) || null;
  out.send_error = `The runner refused the ${step.stage} request or could not be reached${code ? ` (HTTP ${code})` : ''}: ${msg}`.slice(0, 2000);
  out.retryable = !code || code === 429 || code === 502 || code === 503 || code === 504;
} else {
  out.keep_waiting = $now.toMillis() < DateTime.fromISO($('Set the time limit').last().json.wait_until).toMillis() - 1000;
  out.no_answer = !out.keep_waiting;
}
return [{ json: out }];
""")
    if_true(wf, "Stage over?", (2620, YS), "={{ !$json.keep_waiting }}")
    # The runner works on one stage at a time, so a stage can wait in its queue behind another run's long build.
    # That is no failure: the time limit counts from the moment the stage starts.
    if_true(wf, "No answer in time?", (2860, YS), "={{ $json.no_answer === true }}")
    wf.add("Ask the runner", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "GET", "url": "=" + RUNNER + "/jobs/{{ $json.request_id }}",
        "authentication": "genericCredentialType", "genericAuthType": "httpHeaderAuth",
        "options": {"timeout": 20000}}, (3100, YS), credentials=CODE_RUNNER, retryOnFail=True, maxTries=3,
        waitBetweenTries=5000, onError="continueRegularOutput",
        notes="Only when the time limit passed without a result: is the stage still in the runner's queue, or did it "
              "start late? A runner that does not answer changes nothing: the retry gate opens.")
    code(wf, "Still working?", (3340, YS), """
// Queued: wait the full limit again. Running: the limit counts from its start, so a stage that started late keeps its
// full time. Anything else is 'no result', as before.
const step = $('Continue').last().json;
const job = $input.first().json;
const from = job.state === 'queued' ? $now.toISO() : job.state === 'running' ? job.started_at : null;
const waits = !!from && DateTime.fromISO(from).plus({ minutes: step.wait_minutes }).toMillis() > $now.toMillis() + 1000;
return [{ json: waits ? { still_working: true, count_from: from } : { ...$('Stage result').last().json, still_working: false } }];
""")
    if_true(wf, "Wait longer?", (3580, YS), "={{ $json.still_working === true }}")
    wf.link("Route", "Send the stage", 0)
    wf.link("Send the stage", "Set the time limit", 0)
    wf.link("Send the stage", "Stage result", 1)
    wf.chain("Set the time limit", "Wait for the stage", "Stage result", "Stage over?")
    wf.link("Stage over?", "No answer in time?", 0)
    wf.link("Stage over?", "Wait for the stage", 1)
    wf.link("No answer in time?", "Ask the runner", 0)
    wf.link("No answer in time?", "Next step", 1)
    wf.chain("Ask the runner", "Still working?", "Wait longer?")
    wf.link("Wait longer?", "Set the time limit", 0)
    wf.link("Wait longer?", "Next step", 1)

    # ---- a gate: email with a one-time link, wait for the decision page (or GitHub)
    YG = 800
    code(wf, "Compose the gate", (1660, YG), COMPOSE_GATE_JS, lib=True)
    if_true(wf, "Draft to Drive?", (1900, YG), "={{ $json.drive.wanted === true }}",
            notes="Gate 1 with ca_settings.drive_enabled: the draft goes to the client's Google Drive folder first.")

    code(wf, "Draft document", (1900, 1900), DRAFT_DOC_JS, lib=True)
    drive_chain(wf, "Drive", 2140, 1900, "Draft document", "Gate with document")
    code(wf, "Gate with document", (2140, YG), GATE_DOC_JS, lib=True,
         notes="Every gate passes here. Gate 1 with Drive: the link and the Word file are added; when Drive failed, "
               "the gate still goes out and says why.")

    wf.add("New one-time token", "n8n-nodes-base.crypto", 2, {
        "action": "generate", "dataPropertyName": "token", "encodingType": "hex", "stringLength": 40}, (2380, YG),
        notes="160 bits of randomness for the decision link. Stored in ca_runs; cleared at the next step.")
    g = "$('New one-time token').last().json"
    runs_update(wf, "Mark the run waiting", (2620, YG), {
        "status": f"={{{{ {g}.status }}}}", "pending_gate": f"={{{{ {g}.gate }}}}",
        "gate_token": f"={{{{ {g}.token }}}}", "gate_page": f"={{{{ {g}.gate_page }}}}",
        "resume_url": "={{ $execution.resumeUrl }}", "pending_since": "={{ $now.toISO() }}",
        "gate_expires_at": f"={{{{ {g}.expires_at }}}}"}, only=NOT_STOPPED)
    code(wf, "Add the attachment", (2860, YG), """
// The email node attaches files from its input item: the gate, with the Word copy of the draft when there is one.
const doc = $('Gate with document').last();
return [{ json: $('New one-time token').last().json, ...(doc.binary?.docx ? { binary: { docx: doc.binary.docx } } : {}) }];
""")
    link_expr = (f"{RUN}.n8n_url + '/webhook/{DECISION_PATH}?run=' + encodeURIComponent({RUN}.run_id) + '&gate=' + "
                 f"{g}.gate + '&token=' + {g}.token")
    email(wf, "Email the gate", (3100, YG), f"={{{{ {g}.to }}}}", f"={{{{ {g}.subject }}}}",
          f"={{{{ {g}.html.replace('%%DRIVE%%', '').replace('%%DECISION_LINK%%', {link_expr}) }}}}", f"={{{{ {RUN}.sender }}}}",
          attachments=ATTACH_ALL)
    gc = "$('Compose the gate').last().json.copy"
    if_true(wf, "Copy for the admins?", (3100, YG + 200), f"={{{{ !!{gc} }}}}",
            notes="Cost limit and Retry: the admins get a copy without the button. The submitter decides.")
    email(wf, "Email the admin copy", (3340, YG + 200), f"={{{{ {gc}.to }}}}", f"={{{{ {gc}.subject }}}}",
          f"={{{{ {gc}.html }}}}", f"={{{{ {RUN}.sender }}}}", onError="continueRegularOutput")
    d = "$('Gate with document').last().json.drive"
    if_true(wf, "Drive used?", (3340, YG), f"={{{{ {d}.status !== 'off' }}}}")
    insert(wf, "Log the document", (3580, YG - 120), "ca_run_events", {
        "run_id": f"={{{{ {RUN}.run_id }}}}", "at": "={{ $now.toISO() }}",
        "kind": f"={{{{ {d}.status === 'saved' ? 'document saved' : 'document not saved' }}}}",
        "stage": "analyse", "gate": f"={{{{ $('Gate with document').last().json.gate }}}}",
        "outcome": f"={{{{ 'TS draft v' + {d}.version }}}}", "actor": "Google Drive",
        "detail": f"={{{{ {d}.status === 'saved' ? {d}.url + ' (Drive revision ' + {d}.revision + ')' : {d}.reason }}}}",
        "execution_id": f"={{{{ {RUN}.execution_id }}}}"})
    if_true(wf, "Saved to Drive?", (3820, YG - 120), f"={{{{ {d}.status === 'saved' }}}}")
    runs_update(wf, "Save the Drive folder", (4060, YG - 200), {"drive_folder": f"={{{{ {d}.folder_url }}}}"})
    wf.add("Wait for the decision", "n8n-nodes-base.wait", 1.1, {
        "resume": "webhook", "httpMethod": "POST", "incomingAuthentication": "headerAuth",
        "limitWaitTime": True, "limitType": "atSpecifiedTime",
        "maxDateAndTime": "={{ $('Compose the gate').last().json.expires_at }}", "options": {}},
        (4300, YG), webhookId=nid("ca-code-run", "decision/webhook"), credentials=GATE_DECISION,
        notes="Woken only by CA – decision or CA – GitHub events (X-Gate-Token). Past gate_expiry_hours the gate "
              "expires and the run closes; CA – scheduler sends reminders before that.")
    code(wf, "Decision received", (4540, YG), """
// The answer that woke the run, or null when the gate expired. Woken by n8n before the gate's limit without an
// answer: the wait goes on (keep_waiting).
const step = $('Continue').last().json;
const j = $input.first().json;
const answer = j.body && typeof j.body === 'object' && j.body.gate === step.gate ? j.body : null;
if (j.body && !answer) throw new Error(`A decision for gate ${j.body.gate} arrived while ${step.gate} was open.`);
const keep_waiting = !answer && $now.toMillis() < DateTime.fromISO($('Compose the gate').last().json.expires_at).toMillis() - 1000;
return [{ json: { kind: 'decision', gate: step.gate, ctx: step.gate_ctx, answer, at: $now.toISO(), keep_waiting } }];
""")
    if_true(wf, "Answered or expired?", (4540, YG + 240), "={{ !$json.keep_waiting }}")
    if_true(wf, "Memory decided?", (4780, YG), "={{ $json.gate === 'gate5' && !!$json.answer }}")
    code(wf, "Memory decisions", (5020, YG - 100), """
const d = $('Decision received').last().json;
const run = $('New run').first().json;
return d.answer.lessons.map((l) => ({ json: { run_id: run.run_id, client: run.client, project: run.project,
  candidate_id: l.id, decision: l.decision === 'Keep' ? (l.added ? 'added' : l.edited ? 'kept, edited' : 'kept') : 'rejected',
  statement: l.decision === 'Keep' ? l.statement : '', original_statement: l.original_statement, evidence: l.evidence,
  suggested_level: l.suggested_level, final_level: l.decision === 'Keep' ? l.level : '', sensitive: l.sensitive,
  curator: d.answer.actor ?? '', decided_at: d.answer.decided_at } }));
""")
    insert(wf, "Log memory decisions", (5260, YG - 100), "ca_memory_decisions",
           {k: f"={{{{ $json.{k} }}}}" for k, _ in TABLES["ca_memory_decisions"]})
    code(wf, "Back to the run", (5500, YG - 100), "return [{ json: $('Decision received').last().json }];")
    if_true(wf, "OCA added at Gate 1?", (5020, YG + 200),
            "={{ $json.gate === 'gate1' && $json.answer?.decision === 'Approve' && ($json.answer?.oca ?? []).some((o) => o.added) }}",
            notes="The submitter added an OCA repository the agent proposed: it joins the client's list (ca_clients) for "
                  "this run and every later run, and the shared OCA library fetches it.")
    wf.add("Read the client OCA list", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "get", "dataTableId": table("ca_clients"), "matchType": "allConditions",
        "filters": row_filter("client", f"={{{{ {RUN}.client }}}}"), "returnAll": False, "limit": 1},
        (5260, YG + 200), alwaysOutputData=True)
    code(wf, "Add the approved OCA repositories", (5500, YG + 200), OCA_JS + f"""
// The client's OCA list as it is now (an admin may have changed it since the run started), plus what Gate 1 added, each at
// the commit the Gate 1 page showed. A commit the client already has for one of them stays.
const d = $('Decision received').last().json;
const row = $input.first().json ?? {{}};
const added = ocaEntries((d.answer.oca ?? []).filter((o) => o.added));
const have = ocaEntries(row.oca_repos), now = ocaEntries([...have, ...added]);
return [{{ json: {{ client: {RUN}.client, oca_repos: ocaWords(now).join(', '), added: ocaWords(added), changes: ocaChanges(have, now),
  changed_by: `${{d.answer.actor ?? 'submitter'}} (Gate 1 of run ${{{RUN}.run_id}})` }} }}];
""")
    wf.add("Save the client OCA list", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "update", "dataTableId": table("ca_clients"), "matchType": "allConditions",
        "filters": row_filter("client", "={{ $json.client }}"),
        "columns": mapping("ca_clients", {"oca_repos": "={{ $json.oca_repos }}", "changed_by": "={{ $json.changed_by }}",
                                          "changed_at": "={{ $now.toISO() }}"}), "options": {}}, (5740, YG + 200))
    code(wf, "OCA additions to log", (5980, YG + 40), f"""
const n = $('Add the approved OCA repositories').first().json;
return n.changes.map((x) => ({{ json: {{ client: n.client, at: $now.toISO(), ...x, actor: $('Decision received').last().json.answer.actor ?? '',
  run_id: {RUN}.run_id, detail: 'Added at Gate 1.' }} }}));
""")
    insert(wf, "Log the OCA additions", (6220, YG + 40), "ca_client_events",
           {k: f"={{{{ $json.{k} }}}}" for k, _ in TABLES["ca_client_events"]}, onError="continueRegularOutput")
    wf.add("Fetch the added OCA repositories", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{RUNNER}/refs/sync", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify({ repos: $('Add the approved OCA repositories').first().json.added, "
                    "version: " + RUN + ".version, wait: false, "
                    "...(" + RUN + ".mode === 'live' ? {} : { simulate: true }) }) }}",
        "options": {"timeout": 30000, "response": {"response": {"fullResponse": True, "neverError": True}}}},
        (6700, YG + 200), credentials=CODE_RUNNER, onError="continueRegularOutput",
        notes="Starts the fetch in the background. If it cannot start now, the build fetches the repository itself "
              "before the agent runs.")
    code(wf, "Back to the run after OCA", (6940, YG + 200), "return [{ json: $('Decision received').last().json }];")
    read_settings(wf, "Read the admins", (5980, YG + 200))
    code(wf, "OCA change email", (6220, YG + 200), OCA_JS + OCA_HTML_JS + GATE1_OCA_EMAIL_JS, lib=True,
         notes="The client register changed during a run: the admins are told, as for any change to a client.")
    email(wf, "Email the admins about OCA", (6460, YG + 200), "={{ $json.to }}", "={{ $json.subject }}",
          "={{ $json.html }}", f"={{{{ {RUN}.sender }}}}", onError="continueRegularOutput",
          notes="If the email cannot be sent, the run goes on: the change is in ca_clients and the run's history.")
    if_true(wf, "Merge verified?", (5260, YG + 440), "={{ $json.gate !== 'gate3' || $json.answer?.merge_check?.ok !== false }}",
            notes="Gate 3 on GitHub: was the merged commit approved in a review, and is it the one Gate 2 checked? If not, "
                  "the admins get an email at once, the Gate 4 page says so, and the run's record keeps it.")
    code(wf, "Merge warning email", (5500, YG + 440), MERGE_WARNING_JS, lib=True)
    email(wf, "Email the merge warning", (5740, YG + 440), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}",
          f"={{{{ {RUN}.sender }}}}", onError="continueRegularOutput",
          notes="If the email cannot be sent, the run goes on: the warning is on the Gate 4 page and in the run's history.")
    code(wf, "Back to the run after the warning", (5980, YG + 440), "return [{ json: $('Decision received').last().json }];")
    wf.link("Route", "Compose the gate", 1)
    wf.chain("Compose the gate", "Draft to Drive?")
    wf.link("Draft to Drive?", "Draft document", 0)
    wf.link("Draft to Drive?", "Gate with document", 1)
    wf.chain("Gate with document", "New one-time token", "Mark the run waiting", "Add the attachment", "Email the gate",
             "Copy for the admins?")
    wf.link("Copy for the admins?", "Email the admin copy", 0)
    wf.link("Copy for the admins?", "Drive used?", 1)
    wf.link("Email the admin copy", "Drive used?")
    wf.link("Drive used?", "Log the document", 0)
    wf.link("Drive used?", "Wait for the decision", 1)
    wf.link("Log the document", "Saved to Drive?")
    wf.link("Saved to Drive?", "Save the Drive folder", 0)
    wf.link("Saved to Drive?", "Wait for the decision", 1)
    wf.link("Save the Drive folder", "Wait for the decision")
    wf.chain("Wait for the decision", "Decision received", "Answered or expired?")
    wf.link("Answered or expired?", "Memory decided?", 0)
    wf.link("Answered or expired?", "Wait for the decision", 1)
    wf.link("Memory decided?", "Memory decisions", 0)
    wf.link("Memory decided?", "OCA added at Gate 1?", 1)
    wf.link("OCA added at Gate 1?", "Read the client OCA list", 0)
    wf.link("OCA added at Gate 1?", "Merge verified?", 1)
    wf.link("Merge verified?", "Next step", 0)
    wf.link("Merge verified?", "Merge warning email", 1)
    wf.chain("Merge warning email", "Email the merge warning", "Back to the run after the warning", "Next step")
    wf.chain("Read the client OCA list", "Add the approved OCA repositories", "Save the client OCA list",
             "Read the admins", "OCA change email", "Email the admins about OCA",
             "Fetch the added OCA repositories", "Back to the run after OCA", "Next step")
    wf.chain("Save the client OCA list", "OCA additions to log", "Log the OCA additions")
    wf.chain("Memory decisions", "Log memory decisions", "Back to the run", "Next step")

    return wf.done({"errorWorkflow": WF_ERROR, "saveManualExecutions": True,
             "saveDataSuccessExecution": "all", "saveDataErrorExecution": "all"})


# ================================================================ CA – GitHub events (Workflow B)

def build_github(target):
    wf = WF("ca-github-events", WF_GITHUB, "CA – GitHub events", target)
    wf.note("Note: GitHub events", (0, -330), (
        "## CA – GitHub events (Workflow B)\n"
        "The GitHub App's webhook: GitHub reports pull request events of every client repo the app is installed "
        "on to this one address.\n\n"
        "1. The runner checks GitHub's signature (X-Hub-Signature-256, the app's webhook secret). Unsigned or "
        "wrongly signed deliveries are refused with 401 before anything is read.\n"
        "2. The repo must be a client's code repo in ca_clients and the branch a run branch (run/R-…).\n"
        "3. Merged, changes requested or closed decides Gate 3 of a run waiting there; anything else is ignored "
        "(and logged when it names a run). A merge is first checked with GitHub: approved in a review, and the commit "
        "Gate 2 checked. If not, the run goes on but the admins are told.\n\n"
        "Laptop: GitHub reaches this address only through a tunnel; the automated tests send signed deliveries."),
        width=640, height=330)
    webhook(wf, "GitHub", (0, 120), GITHUB_PATH, "POST", "responseNode", options={"rawBody": True},
            notes="The GitHub App's webhook URL: <n8n address>/webhook/" + GITHUB_PATH + ". No n8n credential: "
                  "GitHub proves each delivery with its signature, which the next nodes check.")
    code(wf, "Read the delivery", (240, 120), """
// The exact bytes GitHub signed (the raw body), its signature and the event name.
const item = $input.first();
const h = Object.fromEntries(Object.entries(item.json.headers ?? {}).map(([k, v]) => [k.toLowerCase(), v]));
const key = Object.keys(item.binary ?? {})[0];
const raw = key ? await this.helpers.getBinaryDataBuffer(0, key) : Buffer.alloc(0);
let payload = {};
try { payload = JSON.parse(raw.toString('utf8') || '{}'); } catch (e) { payload = {}; }
return [{ json: { signature: String(h['x-hub-signature-256'] ?? ''), body_base64: raw.toString('base64'),
  event: String(h['x-github-event'] ?? ''), delivery: String(h['x-github-delivery'] ?? ''), payload } }];
""")
    wf.add("Check the signature", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{RUNNER}/github/verify", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify({ signature: $json.signature, body_base64: $json.body_base64 }) }}",
        "options": {"timeout": 20000}}, (480, 120), credentials=CODE_RUNNER, retryOnFail=True, maxTries=2,
        waitBetweenTries=2000, onError="continueErrorOutput",
        notes="The runner holds the app's webhook secret and compares GitHub's HMAC-SHA256 signature in constant "
              "time. The secret never enters n8n.")
    if_true(wf, "Signed by GitHub?", (720, 60), "={{ $json.valid === true }}")
    respond(wf, "Refuse the delivery", (960, 260), "={{ JSON.stringify({ error: 'The delivery is not signed with the GitHub App webhook secret.', reason: $json.reason }) }}",
            "={{ 401 }}", content_type="application/json")
    respond(wf, "Cannot check now", (720, 380), "={{ JSON.stringify({ error: 'The signature could not be checked now: the runner is unreachable or has no GitHub App webhook secret. Redeliver it from the GitHub App settings (Advanced, Recent deliveries) once that is fixed.' }) }}",
            "={{ 503 }}", content_type="application/json")
    read_clients(wf, "Read clients", (960, 40))
    code(wf, "Read the event", (1200, 40), r"""
// Turns a GitHub event into a Gate 3 outcome for one run, or says why it is ignored.
const d = $('Read the delivery').first().json;
const event = d.event, p = d.payload ?? {};
const repoOf = (url) => String(url ?? '').replace(/^https:\/\/github\.com\//, '').replace(/\.git$/, '').toLowerCase();
const clients = $input.all().map((i) => i.json).filter((r) => r?.client);
const fullName = p.repository?.full_name ?? '';
const client = clients.find((r) => repoOf(r.code_repo) === fullName.toLowerCase())?.client;
const pr = p.pull_request ?? {};
const branch = pr.head?.ref ?? '';
const m = branch.match(/^run\/(R-[0-9]{8}-[0-9]+)$/);
const out = { event, action: p.action ?? '', delivery: d.delivery, repo: fullName, client: client ?? '', branch, run_id: m?.[1] ?? '',
  pr_url: pr.html_url ?? '', head_sha: String(pr.head?.sha ?? ''), pull_number: Number(pr.number) || 0, review_id: Number(p.review?.id) || 0,
  relevant: false, reason: '', outcome: '', comment: '', actor: '' };
if (event === 'ping') out.reason = 'ping: GitHub checked the webhook address';
else if (!client) out.reason = `repository ${fullName || '(none)'} is not the code repo of a client in ca_clients`;
else if (!out.run_id) out.reason = `branch ${branch || '(none)'} is not a run branch`;
else if (event === 'pull_request' && p.action === 'closed') {
  out.relevant = true;
  out.outcome = pr.merged ? 'Merged' : 'Closed without merging';
  out.actor = (pr.merged ? pr.merged_by?.login : p.sender?.login) ?? '';
} else if (event === 'pull_request_review' && p.action === 'submitted' && String(p.review?.state).toLowerCase() === 'changes_requested') {
  out.relevant = true;
  out.outcome = 'Changes requested';
  out.actor = p.review?.user?.login ?? '';
  out.comment = String(p.review?.body ?? '').slice(0, 4000) || 'Changes requested in GitHub (no comment).';
} else out.reason = `${event} ${p.action ?? ''} does not decide Gate 3`;
return [{ json: out }];
""")
    if_true(wf, "Decides Gate 3?", (1440, 40), "={{ $json.relevant }}")
    runs_get(wf, "Find the run", (1680, -40), "run_id", "={{ $json.run_id }}")
    code(wf, "Check the run", (1920, -40), GITHUB_OUTCOME_JS + r"""
const e = $('Read the event').first().json;
const row = $input.first().json;
const PAST = { Merged: 'merged', 'Changes requested': 'changes requested', 'Closed without merging': 'closed without merging' };
let reason = '';
if (!row?.run_id) reason = `run ${e.run_id} not found`;
else if (row.client !== e.client) reason = `run ${e.run_id} belongs to client ${row.client}, not to ${e.client}`;
else if (row.pending_gate !== 'gate3') reason = `run ${e.run_id} is not waiting at Gate 3 (status: ${row.status})`;
const label = PAST[e.outcome];
// A merge is checked with the runner before it decides anything: approved in a review, and the commit Gate 2 checked.
// Test runs: the event's commit says which answer is simulated.
const since = DateTime.fromISO(String(row?.pending_since));
const facts = mergeFacts(row ?? {});
return [{ json: { ok: !reason, reason, run_id: e.run_id, merged: e.outcome === 'Merged',
  merge_request: { repo: e.repo, pull_number: e.pull_number || Number(e.pr_url.match(/\/pull\/(\d+)/)?.[1]) || 0, branch: e.branch,
    since: since.isValid ? since.toUTC().toISO() : '', ...facts,
    ...(row?.mode === 'live' ? {} : { simulate: e.head_sha && e.head_sha !== facts.commit ? 'merged_unverified' : 'merged' }) },
  line_comments: e.outcome === 'Changes requested' && e.pull_number > 0 && e.review_id > 0,
  comments_request: { repo: e.repo, pull_number: e.pull_number, review_id: e.review_id, simulate: row?.mode !== 'live' },
  resume: String(row?.resume_url ?? '').replace(/^https?:\/\/[^/]+/, 'http://127.0.0.1:5678'),
  answer: { gate: 'gate3', outcome: e.outcome, comment: e.comment, actor: e.actor ? `${e.actor} (GitHub)` : 'GitHub',
    source: 'github', decided_at: $now.toISO(), label,
    record: `${label} ${$now.toFormat('yyyy-MM-dd HH:mm')} by ${e.actor || 'unknown'} on GitHub${e.comment ? ': ' + e.comment.replace(/\s+/g, ' ').slice(0, 300) : ''}` } } }];
""")
    if_true(wf, "Waiting at Gate 3?", (2160, -40), "={{ $json.ok }}")
    if_true(wf, "Line comments?", (2400, -200), "={{ $json.line_comments }}")
    wf.add("Read the line comments", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{RUNNER}/github/review-comments", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.comments_request) }}", "options": {"timeout": 30000}}, (2640, -320),
        credentials=CODE_RUNNER, retryOnFail=True, maxTries=2, waitBetweenTries=2000, onError="continueErrorOutput",
        notes="GitHub's review event holds only the review's summary. The comments on the lines of code are read "
              "from GitHub (by the runner, which holds the app's key) and passed to the build with it.")
    code(wf, "Add the line comments", (2880, -260), r"""
// The change request as the build receives it: the review's summary, then each comment on a line of code.
// When GitHub cannot be asked, the run still goes on, with a note to read the comments on the pull request.
const c = $('Check the run').first().json;
const j = $input.first().json;
const list = Array.isArray(j.comments) ? j.comments : null;
const err = j.error ? (typeof j.error === 'string' ? j.error : (j.error.message ?? JSON.stringify(j.error))) : (j.message ?? 'no answer');
let comment = c.answer.comment, record = c.answer.record;
if (list && list.length) {
  comment += '\n\nLine comments:\n' + list.map((x) => `- ${x.path}${x.line ? ':' + x.line : ''} (${x.user}): ${x.body}`).join('\n');
  record += ` (+${list.length} line comment${list.length === 1 ? '' : 's'})`;
} else if (!list) {
  comment += `\n\n(The line comments of this review could not be read: ${String(err).slice(0, 300)}. Read them on the pull request.)`;
}
return [{ json: { ...c, answer: { ...c.answer, comment: comment.slice(0, 12000), record, line_comments: list ? list.length : null } } }];
""")
    if_true(wf, "Merged?", (2640, -120), "={{ $json.merged }}")
    wf.add("Check the merge", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{RUNNER}/github/pr-status", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.merge_request) }}", "options": {"timeout": 30000}}, (2880, -100),
        credentials=CODE_RUNNER, retryOnFail=True, maxTries=2, waitBetweenTries=2000, onError="continueErrorOutput",
        notes="The event says merged; the runner reads from GitHub who approved it and whether the merged commit is the one "
              "Gate 2 checked. When GitHub cannot be asked, nothing is decided: the 10-minute check asks again.")
    code(wf, "Add the merge check", (3120, -160), GITHUB_OUTCOME_JS + r"""
const c = $('Check the run').first().json, g = $input.first().json;
const { outcome, merge_check, note } = githubOutcome(g);
if (outcome !== 'Merged') throw new Error(`GitHub now says the pull request is ${g.state ?? 'unknown'}, not merged`);
return [{ json: { ...c, answer: { ...c.answer, merge_check, record: c.answer.record + note } } }];
""", onError="continueErrorOutput")
    wf.add("Resume the run", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": "={{ $json.resume }}", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.answer) }}", "options": {"timeout": 20000}}, (3600, -120),
        credentials=GATE_DECISION, onError="continueErrorOutput")
    code(wf, "Resumed", (3840, -180), "return [{ json: { result: 'resumed', run_id: $('Check the run').first().json.run_id, outcome: $('Check the run').first().json.answer.outcome } }];")
    code(wf, "Not resumed", (3840, -40), "return [{ json: { result: 'ignored', run_id: $('Check the run').first().json.run_id, reason: 'the run did not accept the event (no longer waiting)' } }];")
    code(wf, "Ignored", (2400, 80), """
const e = $('Read the event').first().json;
const c = $('Check the run').isExecuted ? $('Check the run').first().json : null;
// A merge that could not be checked with GitHub just now: the run keeps waiting, and the 10-minute check decides it.
if (c?.ok) {
  const j = $input.first().json, err = typeof j.error === 'string' ? j.error : (j.error?.message ?? j.message ?? 'no answer');
  return [{ json: { result: 'waiting', run_id: e.run_id,
    reason: `The pull request is merged, but GitHub could not be asked who approved it (${String(err).slice(0, 300)}). The 10-minute check decides Gate 3.` } }];
}
return [{ json: { result: 'ignored', run_id: e.run_id, reason: c?.reason || e.reason } }];
""")
    if_true(wf, "Names a run?", (2640, 80), "={{ !!$json.run_id }}")
    insert(wf, "Log the ignored event", (2880, 160), "ca_run_events", {
        "run_id": "={{ $json.run_id }}", "at": "={{ $now.toISO() }}",
        "kind": "={{ $json.result === 'waiting' ? 'github check failed' : 'github event ignored' }}", "gate": "gate3",
        "outcome": "={{ $('Read the event').first().json.event + ' ' + $('Read the event').first().json.action }}",
        "actor": "GitHub", "detail": "={{ $json.reason }}"})
    code(wf, "Reply", (3120, 160), "return [{ json: $('Ignored').first().json }];")
    respond(wf, "Answer GitHub", (4080, -40), "={{ JSON.stringify($json) }}", "={{ 200 }}", content_type="application/json")
    wf.chain("GitHub", "Read the delivery", "Check the signature", "Signed by GitHub?")
    wf.link("Check the signature", "Cannot check now", 1)
    wf.link("Signed by GitHub?", "Read clients", 0)
    wf.link("Signed by GitHub?", "Refuse the delivery", 1)
    wf.chain("Read clients", "Read the event", "Decides Gate 3?")
    wf.link("Decides Gate 3?", "Find the run", 0)
    wf.link("Decides Gate 3?", "Ignored", 1)
    wf.chain("Find the run", "Check the run", "Waiting at Gate 3?")
    wf.link("Waiting at Gate 3?", "Line comments?", 0)
    wf.link("Waiting at Gate 3?", "Ignored", 1)
    wf.link("Line comments?", "Read the line comments", 0)
    wf.link("Line comments?", "Merged?", 1)
    wf.link("Merged?", "Check the merge", 0)
    wf.link("Merged?", "Resume the run", 1)
    wf.link("Check the merge", "Add the merge check", 0)
    wf.link("Check the merge", "Ignored", 1)
    wf.link("Add the merge check", "Resume the run", 0)
    wf.link("Add the merge check", "Ignored", 1)
    wf.link("Read the line comments", "Add the line comments", 0)
    wf.link("Read the line comments", "Add the line comments", 1)
    wf.link("Add the line comments", "Resume the run")
    wf.link("Resume the run", "Resumed", 0)
    wf.link("Resume the run", "Not resumed", 1)
    wf.chain("Ignored", "Names a run?")
    wf.link("Names a run?", "Log the ignored event", 0)
    wf.link("Names a run?", "Reply", 1)
    wf.link("Log the ignored event", "Reply")
    for end in ("Resumed", "Not resumed", "Reply"):
        wf.link(end, "Answer GitHub")

    # ---- the safety net: a delivery GitHub sent while n8n (or the tunnel) was down never arrives, and GitHub does
    # not resend it on its own. Every 10 minutes the runs waiting at Gate 3 are compared with GitHub itself.
    YC = 700
    wf.note("Note: missed events", (0, YC - 330), (
        "## Missed GitHub events\n"
        "Every 10 minutes: each live run waiting at Gate 3 for more than 10 minutes is checked against GitHub "
        "(through the runner). A pull request that was merged or closed, or a review that requested changes after "
        "the gate opened, decides Gate 3 as the webhook would have, and the run log says the event was caught up.\n\n"
        "A check GitHub cannot answer is logged at most once every 6 hours per run; the run keeps waiting, and the "
        "Gate 3 reminders still go out."), width=640, height=260)
    wf.add("Every 10 minutes", "n8n-nodes-base.scheduleTrigger", 1.2, {
        "rule": {"interval": [{"field": "minutes", "minutesInterval": 10}]}}, (0, YC))
    webhook(wf, "Check now", (0, YC + 220), GITHUB_CHECK_PATH, "POST", "onReceived", auth=CA_API,
            notes="The same check at once. Body (tests): {\"grace_minutes\": 0, \"simulate\": {\"<run id>\": "
                  "\"merged\"|\"merged_unverified\"|\"closed\"|\"changes_requested\"|\"open\"}}; simulate applies to test runs only.")
    wf.add("Runs at Gate 3", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "get", "dataTableId": table("ca_runs"), "matchType": "allConditions",
        "filters": {"conditions": [{"keyName": "pending_gate", "condition": "eq", "keyValue": "gate3"},
                                   {"keyName": "finished_at", "condition": "isEmpty"}]}, "returnAll": True},
        (240, YC + 100), alwaysOutputData=True)
    code(wf, "Pull requests to check", (480, YC + 100), GITHUB_OUTCOME_JS + rf"""
// Runs whose Gate 3 GitHub decides (live runs, and the GitHub test mode) and that have waited long enough for the
// webhook to have arrived. Test runs are checked only when the check names their simulated answer.
const body = $('Check now').isExecuted ? ($('Check now').first().json.body ?? {{}}) : {{}};
const grace = body.grace_minutes != null ? Number(body.grace_minutes) : 10;
const sim = body.simulate ?? {{}};
const out = [];
for (const item of $input.all()) {{
  const r = item.json;
  if (!r?.run_id || r.pending_gate !== 'gate3' || !r.resume_url || r.finished_at) continue;
  if (!String(r.n8n_execution ?? '').includes('/workflow/{CODE_RUN_ID}/')) continue;   // runs of this layout only
  if (r.mode !== 'live' && r.mode !== 'sim-github') continue;
  if (r.mode !== 'live' && !sim[r.run_id]) continue;
  const since = DateTime.fromISO(String(r.pending_since));
  if (!since.isValid || $now.diff(since, 'minutes').minutes < grace) continue;
  const repo = String(r.code_repo ?? '').replace(/^https:\/\/github\.com\//, '').replace(/\.git$/, '');
  const number = Number(String(r.pr_url ?? '').match(/\/pull\/(\d+)/)?.[1]) || (r.mode === 'live' ? 0 : 1);
  if (!repo || !number) continue;
  out.push({{ json: {{ run_id: r.run_id, client: r.client, mode: r.mode, pr_url: r.pr_url,
    resume: String(r.resume_url).replace(/^https?:\/\/[^/]+/, 'http://127.0.0.1:5678'),
    ask: {{ repo, pull_number: number, branch: `run/${{r.run_id}}`, since: since.toUTC().toISO(), ...mergeFacts(r),
      ...(r.mode === 'live' ? {{}} : {{ simulate: sim[r.run_id] }}) }} }} }});
}}
return out;
""")
    wf.add("Ask GitHub", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{RUNNER}/github/pr-status", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.ask) }}", "options": {"timeout": 30000}}, (720, YC + 100),
        credentials=CODE_RUNNER, onError="continueRegularOutput",
        notes="The runner reads the pull request and its reviews with the GitHub App (pull_requests: read).")
    code(wf, "Decided on GitHub?", (960, YC + 100), GITHUB_OUTCOME_JS + r"""
// GitHub's answer for each run, as the Gate 3 decision the webhook would have brought, or a failure to log.
const asked = $('Pull requests to check').all().map((i) => i.json);
const memo = $getWorkflowStaticData('global');
memo.failed_at = memo.failed_at ?? {};
const out = [];
$input.all().forEach((item, i) => {
  const a = asked[i], g = item.json ?? {};
  if (!a) return;
  if (g.error || !g.state) {
    const last = memo.failed_at[a.run_id];
    if (last && $now.diff(DateTime.fromISO(last), 'hours').hours < 6) return;
    memo.failed_at[a.run_id] = $now.toISO();
    const why = typeof g.error === 'string' ? g.error : (g.error?.message ?? g.message ?? 'no answer');
    out.push({ json: { kind: 'log', run_id: a.run_id, event: { kind: 'github check failed', outcome: '', actor: 'n8n',
      detail: `GitHub could not be asked about the pull request: ${String(why).slice(0, 500)}. The run keeps waiting at Gate 3.` } } });
    return;
  }
  delete memo.failed_at[a.run_id];
  const { outcome, actor, comment, lines, label, merge_check, note } = githubOutcome(g);
  if (!outcome) return;
  out.push({ json: { kind: 'resume', run_id: a.run_id, resume: a.resume, outcome,
    answer: { gate: 'gate3', outcome, comment, actor: actor ? `${actor} (GitHub)` : 'GitHub',
      source: 'github (caught up)', decided_at: $now.toISO(), label, line_comments: g.review ? lines : null, ...(merge_check ? { merge_check } : {}),
      record: `${label} ${$now.toFormat('yyyy-MM-dd HH:mm')} by ${actor || 'unknown'} on GitHub, found by the 10-minute check (the webhook delivery did not arrive)` + note
        + (lines ? ` (+${lines} line comment${lines === 1 ? '' : 's'})` : '') + (comment ? ': ' + comment.split('\n')[0].slice(0, 300) : '') } } });
});
return out;
""")
    if_true(wf, "Resume?", (1200, YC + 100), "={{ $json.kind === 'resume' }}")
    wf.add("Resume the waiting run", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": "={{ $json.resume }}", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.answer) }}", "options": {"timeout": 20000}}, (1440, YC),
        credentials=GATE_DECISION, onError="continueRegularOutput")
    code(wf, "Caught up", (1680, YC), """
// One run log entry per run: caught up, or already decided meanwhile (the webhook arrived after all).
const sent = $('Resume?').all().map((i) => i.json).filter((x) => x.kind === 'resume');
return $input.all().map((item, i) => {
  const d = sent[i], ok = !item.json?.error;
  return { json: { run_id: d.run_id, event: { kind: ok ? 'github event caught up' : 'github event not applied', outcome: d.outcome,
    actor: d.answer.actor, detail: ok ? 'The webhook delivery did not arrive; the 10-minute check found it on GitHub and decided Gate 3.'
      : 'Found on GitHub, but the run no longer waited at Gate 3 (already decided).' } } };
});
""")
    insert(wf, "Log the check", (1920, YC + 100), "ca_run_events", {
        "run_id": "={{ $json.run_id }}", "at": "={{ $now.toISO() }}", "kind": "={{ $json.event.kind }}", "gate": "gate3",
        "outcome": "={{ $json.event.outcome }}", "actor": "={{ $json.event.actor }}", "detail": "={{ $json.event.detail }}"})
    wf.link("Every 10 minutes", "Runs at Gate 3")
    wf.link("Check now", "Runs at Gate 3")
    wf.chain("Runs at Gate 3", "Pull requests to check", "Ask GitHub", "Decided on GitHub?", "Resume?")
    wf.link("Resume?", "Resume the waiting run", 0)
    wf.link("Resume?", "Log the check", 1)
    wf.chain("Resume the waiting run", "Caught up", "Log the check")
    return wf.done({"errorWorkflow": WF_ERROR})


GITHUB_OUTCOME_JS = r"""
// GitHub's answer about a run's pull request (runner POST /github/pr-status) as the Gate 3 outcome it means:
// merged, closed without merging, or a change request submitted after the gate opened; '' while it is just open.
const GITHUB_PAST = { Merged: 'merged', 'Changes requested': 'changes requested', 'Closed without merging': 'closed without merging' };
// A merge also carries merge_check (runner): approved by whom, and whether the merged commit is the one Gate 2 checked.
// note: that in a few words, for the run's record.
function githubOutcome(g) {
  let outcome = '', actor = g.by || '', comment = '', lines = 0, merge_check = null, note = '';
  if (g.state === 'merged') {
    outcome = 'Merged';
    const m = g.merge_check ?? { ok: false, problems: ['the runner did not report who approved it'] };
    merge_check = { ok: m.ok === true, problems: (m.problems ?? []).map(String), approved_by: (m.approved_by ?? []).map(String),
      commit: String(m.commit ?? ''), expected: String(m.expected ?? '') };
    note = merge_check.ok ? ` (approved by ${merge_check.approved_by.join(', ')}; the commit Gate 2 checked)`
      : ` (NOT VERIFIED: ${merge_check.problems.join('; ')})`;
  }
  else if (g.state === 'closed') outcome = 'Closed without merging';
  else if (g.review) {
    outcome = 'Changes requested';
    actor = g.review.user || '';
    const list = g.review.comments ?? [];
    lines = list.length;
    comment = (String(g.review.body ?? '').trim() || 'Changes requested in GitHub (no comment).')
      + (list.length ? '\n\nLine comments:\n' + list.map((x) => `- ${x.path}${x.line ? ':' + x.line : ''} (${x.user}): ${x.body}`).join('\n') : '');
  }
  return { outcome, actor, comment: comment.slice(0, 12000), lines, label: GITHUB_PAST[outcome] ?? '', merge_check, note };
}
// What the runner needs to check a merge: the commit Gate 2 checked last and the base branch, from the run's row.
const mergeFacts = (row) => ({ commit: /^[0-9a-f]{7,64}$/.test(row.commit ?? '') ? row.commit : '', base: row.base_branch ?? '' });
"""


# ================================================================ CA – clients (the client register)

CLIENTS_CHECK_JS = r"""
// The admin request as a client record, checked. Same rules for the form (which calls this API) and other callers.
const b = $('Clients API').first().json.body ?? {};
const s = $('Read settings').first().json;
const rows = $('Read clients').all().map((i) => i.json).filter((r) => r?.client);
const VERSIONS = %(versions)s;
const clean = (v) => String(v ?? '').trim();
const errors = [];
let status = 400;
function repo(v, label) {
  const t = clean(v).replace(/^git@github\.com:/i, 'https://github.com/').replace(/\/+$/, '');
  const m = t.match(/^(?:https?:\/\/(?:www\.)?github\.com\/)?([A-Za-z0-9][A-Za-z0-9-]{0,38})\/([A-Za-z0-9._-]{1,100}?)(?:\.git)?$/i);
  if (!m) { errors.push(`${label}: give it as owner/repository or its GitHub address.`); return ''; }
  return `https://github.com/${m[1]}/${m[2]}.git`;
}
// OCA repositories: names on github.com/OCA ("partner-contact"; "OCA/x" and full addresses are accepted too), each alone (its
// current commit is taken) or with the commit production runs ("partner-contact@<40 characters>").
function ocaList(v) {
  const items = Array.isArray(v) ? v : String(v ?? '').split(/[,;\s]+/);
  const out = [], bad = [], short = [], twice = [];
  for (const item of items) {
    const word = String(item ?? '').trim().toLowerCase().replace(/\/+$/, ''), cut = word.indexOf('@');
    const n = (cut < 0 ? word : word.slice(0, cut)).replace(/^(https?:\/\/(www\.)?github\.com\/)?(oca\/)?/, '').replace(/\.git$/, '');
    const commit = cut < 0 ? '' : word.slice(cut + 1);
    if (!word) continue;
    if (!/^[a-z0-9][a-z0-9._-]{0,99}$/.test(n) || n.includes('..')) { bad.push(String(item).trim().slice(0, 100)); continue; }
    if (cut >= 0 && !/^[0-9a-f]{40}$/.test(commit)) { short.push(`${n}: ${commit.slice(0, 60) || 'nothing'}`); continue; }
    const had = out.find((e) => e.repo === n);
    if (!had) out.push({ repo: n, commit });
    else if (had.commit && commit && had.commit !== commit) twice.push(n);
    else had.commit = had.commit || commit;
  }
  if (bad.length) errors.push(`OCA repositories: not a repository name: ${bad.join(', ')}. Give the names as on github.com/OCA, for example partner-contact, separated by commas.`);
  if (short.length) errors.push(`OCA repositories: not a full commit: ${short.join(', ')}. Give all 40 characters, as git rev-parse HEAD shows them in production, or only the name for the current commit.`);
  if (twice.length) errors.push(`OCA repositories: ${twice.join(', ')} is named with two commits. A client runs one.`);
  if (out.length > 50) errors.push('OCA repositories: at most 50.');
  return out;
}
const OCA_VERSIONS = VERSIONS;   // the shared OCA library has a copy per supported Odoo version (/refs/oca-<version>)
const action = clean(b.action || 'add').toLowerCase();
// The person: the company email typed on a form, or an API caller's name. An email address must be a company one.
const typed = b.email !== undefined && b.email !== null ? b.email : /@/.test(clean(b.actor)) ? b.actor : null;
const person = typed === null ? null : companyEmail(typed, s);
if (person?.error) errors.push(person.error);
const actor = person ? person.email : clean(b.actor) || 'CA admin API';
let out = { action, actor, login: clean(b.login), simulate: b.simulate ?? null };
if (action === 'add') {
  const client = clean(b.client).toLowerCase();
  const display_name = clean(b.display_name) || client;
  if (!/^[a-z0-9][a-z0-9-]{1,39}$/.test(client)) errors.push('Short name: 2 to 40 lowercase letters, digits or hyphens, starting with a letter or digit.');
  if (display_name.length < 2 || display_name.length > 100) errors.push('Client name must be 2 to 100 characters.');
  const code_repo = repo(b.code_repo, 'Code repository'), memory_repo = repo(b.memory_repo, 'Memory repository');
  const default_branch = clean(b.default_branch) || 'main';
  if (!/^[A-Za-z0-9][A-Za-z0-9._\/-]{0,99}$/.test(default_branch) || default_branch.includes('..')) errors.push('Default branch is not a valid branch name.');
  const version = clean(b.version) || VERSIONS[0];
  if (!VERSIONS.includes(version)) errors.push(`Odoo version must be ${VERSIONS.join(' or ')}: the runner builds and tests on ${VERSIONS.length > 1 ? 'these versions' : 'this version'} only for now.`);
  const edition = clean(b.edition).toLowerCase() || 'community';
  if (!['community', 'enterprise'].includes(edition)) errors.push('Edition must be Community or Enterprise.');
  if (code_repo && code_repo.toLowerCase() === memory_repo.toLowerCase()) errors.push('The memory repository must be a different repository from the code repository.');
  if (b.simulate !== undefined && b.simulate !== null && !['ok', 'not_installed'].includes(b.simulate)) errors.push('simulate must be ok or not_installed (automated tests only).');
  const oca_repos = ocaList(b.oca_repos);
  if (oca_repos.length && !OCA_VERSIONS.includes(version)) errors.push(`OCA repositories can be set for Odoo ${OCA_VERSIONS.join(', ')} clients only for now.`);
  out.oca_repos = ocaWords(oca_repos); out.oca_before = [];
  if (!errors.length) {
    const same = rows.find((r) => r.client === client);
    if (same) errors.push(`A client with the short name ${client} already exists${same.active === false ? ' (inactive)' : ''}. Choose another short name.`);
    const user = rows.find((r) => r.active !== false && String(r.code_repo).toLowerCase() === code_repo.toLowerCase());
    if (user) errors.push(`${code_repo.replace(/^https:\/\/github\.com\/|\.git$/g, '')} is already the code repository of client ${user.client}.`);
    if (errors.length) status = 409;
  }
  out = { ...out, client, display_name, code_repo, memory_repo, default_branch, system: 'odoo', version, edition };
} else if (action === 'set_oca') {
  // A client's OCA repositories (the ones it runs in production). An empty list removes them all. A repository the client
  // has already keeps its commit: that moves only with update_oca.
  const client = clean(b.client).toLowerCase();
  const row = rows.find((r) => r.client === client);
  const oca_repos = ocaList(b.oca_repos), before = ocaEntries(row?.oca_repos);
  const moved = oca_repos.filter((e) => e.commit && before.some((x) => x.repo === e.repo && x.commit && x.commit !== e.commit));
  if (!row) { status = 404; errors.push(`No client with the short name ${client || '(none)'}.`); }
  else if (row.active === false) { status = 409; errors.push(`Client ${client} is inactive.`); }
  else if (moved.length) errors.push(`${moved.map((e) => `${e.repo} is fixed at ${ocaShort(before.find((x) => x.repo === e.repo).commit)}`).join(', ')}. The commit of a repository the client has already changes only with the Update OCA versions form (API: action update_oca).`);
  else if (oca_repos.length && !OCA_VERSIONS.includes(row.version)) errors.push(`Client ${client} runs Odoo ${row.version}: OCA repositories can be set for Odoo ${OCA_VERSIONS.join(', ')} clients only for now.`);
  if (b.simulate !== undefined && b.simulate !== null && !['ok', 'not_installed'].includes(b.simulate)) errors.push('simulate must be ok or not_installed (automated tests only).');
  out = { ...out, client, display_name: row?.display_name ?? client, code_repo: row?.code_repo ?? '', memory_repo: row?.memory_repo ?? '',
    default_branch: row?.default_branch ?? '', system: row?.system ?? '', version: row?.version ?? '', edition: row?.edition ?? '',
    oca_repos: ocaWords(oca_repos), oca_before: before };
} else if (action === 'update_oca') {
  // Moves the client's OCA repositories to other commits: the ones named (a name alone: to its current commit), or all of them.
  const client = clean(b.client).toLowerCase();
  const row = rows.find((r) => r.client === client);
  const typed = ocaList(b.oca_repos), before = ocaEntries(row?.oca_repos);
  const unknown = typed.filter((e) => !before.some((x) => x.repo === e.repo));
  if (!row) { status = 404; errors.push(`No client with the short name ${client || '(none)'}.`); }
  else if (row.active === false) { status = 409; errors.push(`Client ${client} is inactive.`); }
  else if (!before.length) { status = 409; errors.push(`Client ${client} has no OCA repositories. Add them with the Change OCA repositories form.`); }
  else if (unknown.length) errors.push(`Not among ${client}'s OCA repositories: ${unknown.map((e) => e.repo).join(', ')}. Add a repository with the Change OCA repositories form.`);
  if (b.simulate !== undefined && b.simulate !== null && !['ok', 'not_installed'].includes(b.simulate)) errors.push('simulate must be ok or not_installed (automated tests only).');
  out = { ...out, client, display_name: row?.display_name ?? client, code_repo: row?.code_repo ?? '', memory_repo: row?.memory_repo ?? '',
    default_branch: row?.default_branch ?? '', system: row?.system ?? '', version: row?.version ?? '', edition: row?.edition ?? '',
    oca_repos: typed.length ? ocaWords(typed) : before.map((e) => e.repo), oca_before: before };
} else if (action === 'deactivate') {
  const client = clean(b.client).toLowerCase();
  const row = rows.find((r) => r.client === client);
  if (!row) { status = 404; errors.push(`No client with the short name ${client || '(none)'}.`); }
  else if (row.active === false) { status = 409; errors.push(`Client ${client} is already inactive.`); }
  out = { ...out, client, display_name: row?.display_name ?? client, code_repo: row?.code_repo ?? '', memory_repo: row?.memory_repo ?? '',
    default_branch: row?.default_branch ?? '', system: row?.system ?? '', version: row?.version ?? '', edition: row?.edition ?? '',
    oca_repos: ocaWords(ocaEntries(row?.oca_repos)), oca_before: ocaEntries(row?.oca_repos) };
} else errors.push('action must be add, deactivate, set_oca or update_oca.');
const admins = adminsOf(s);
return [{ json: { ...out, ok: !errors.length, status: errors.length ? status : 0, errors, admins, sender: s.sender_email,
  n8n_url: String(s.n8n_url ?? '').replace(/\/$/, '') } }];
"""

MERGE_WARNING_JS = r"""
// The pull request was merged, but not as the framework requires (runner, merge_check): the admins are told at once.
const run = $('New run').first().json;
const a = $('Decision received').last().json.answer, m = a.merge_check;
const pr = $('Decision received').last().json.ctx?.pr_url ?? '';
const code = (c) => c ? `<code>${esc(String(c).slice(0, 12))}</code>` : 'unknown';
const title = 'The merged change needs your attention';
const html = emailHtml({
  preheader: `${title}: ${run.project}`, kicker: 'Gate 3 · pull request', title,
  intro: 'The pull request of this run was merged, but not the way the framework requires. The run goes on, because a merge cannot be taken back from here.',
  facts: runFacts({ ...run, category: $('Next step').last().json.row.category }),
  body: mergeProblems(m) + factsTable([['Pull request', pr ? link(pr) : 'none'], ['Merged by', esc(a.actor ?? '')],
      ['Approved by', esc(m.approved_by.join(', ') || 'nobody')], ['Merged commit', code(m.commit)], ['Checked at Gate 2', code(m.expected)]])
    + `<div style="font-weight:600;margin:16px 0 8px">What to do</div><ol style="margin:0;padding-left:22px">`
    + `<li>Have a developer other than the requester review the merged change on GitHub.</li>`
    + `<li>If something is wrong, ask ${esc(run.approver)} to answer Gate 4 with UAT failed and say what must change, or revert the merge on GitHub.</li>`
    + `<li>Do not release the change to production before that.</li></ol>`,
  cta: '', ctaNote: '', footer: runFooter(run, run.execution_url) });
return [{ json: { to: run.admins.join(', ') || run.approver, subject: `[${run.run_id}] ${title} · ${run.project}`, html } }];
"""

GATE1_OCA_EMAIL_JS = r"""
// Gate 1 added OCA repositories to the client: the admins get the same kind of email as for any client change.
const run = $('New run').first().json;
const d = $('Decision received').last().json;
const before = $('Read the client OCA list').first().json ?? {};
const now = $('Add the approved OCA repositories').first().json;
const s = $input.first().json ?? {};
const people = emailsOf([run.approver, ...adminsOf(s)]);   // the person who decided, and the admins
const added = (d.answer.oca ?? []).filter((o) => o.added);
const name = before.display_name || run.client;
const facts = factsTable([
  ['Client', `<strong>${esc(name)}</strong> (${esc(run.client)})`],
  ['Run', `<strong>${esc(run.run_id)}</strong> · ${esc(run.project)}` + (run.mode === 'live' ? '' : ' ' + badge('Test run (simulated)', C.warn, C.warn_soft))],
  ['Added at Gate 1', added.map((o) => ocaHtmlOf(o) + ((o.modules ?? []).length ? ` (${o.modules.map(esc).join(', ')})` : '')).join('<br>')],
  ['OCA repositories before', ocaHtmlList(ocaEntries(before.oca_repos))],
  ['OCA repositories now', ocaHtmlList(ocaEntries(now.oca_repos))],
  ['Decided by', esc(d.answer.actor ?? '')],
]);
const html = emailHtml({
  preheader: `${name}: OCA repositories added at Gate 1 of run ${run.run_id}.`,
  kicker: 'Clients', title: 'OCA repositories changed',
  intro: `The agent proposed ${added.length > 1 ? 'these OCA repositories' : 'this OCA repository'} during run ${esc(run.run_id)}, and ${esc(d.answer.actor || 'the person who decided')} added ${added.length > 1 ? 'them' : 'it'} to the client at Gate 1. This run and every later run may depend on ${added.length > 1 ? 'their' : 'its'} modules, which Gate 2 installs with the client's module; the shared OCA library fetches ${added.length > 1 ? 'them' : 'it'} now. ${added.length > 1 ? 'Each stays at its commit' : 'It stays at this commit'} until an admin uses the Update OCA versions form. To undo this, an admin uses the Change OCA repositories form.`,
  facts, body: '', cta: '', ctaNote: '',
  footer: 'Sent by the code-automation framework (CA – code run). The client register is the ca_clients data table in n8n.',
});
return [{ json: { to: people.join(', '), subject: `[Clients] OCA repositories changed: ${name} (${run.client})`, html } }];
"""


CLIENTS_EMAIL_JS = r"""
// Confirmation to the admins: what was registered, what the GitHub check found, and what changed for requesters.
const c = $('Check the request').first().json;
const added = c.action === 'add', update = c.action === 'update_oca', setOca = c.action === 'set_oca' || update;
const check = added ? $('Read the check').first().json.check
  : setOca && $('Read the OCA check').isExecuted ? $('Read the OCA check').first().json.check : null;
const oca = added || setOca ? $('OCA commits').first().json : { oca_repos: c.oca_repos, changes: [] };
const ocaTitle = update ? 'OCA versions updated' : 'OCA repositories changed';
const forms = $('Forms refreshed').first().json;
const repoName = (u) => String(u ?? '').replace(/^https:\/\/github\.com\/|\.git$/g, '');
const yes = (v, t, f) => v ? badge(t, C.ok, C.ok_soft) : badge(f, C.bad, C.bad_soft);
const facts = factsTable([
  ['Client', `<strong>${esc(c.display_name)}</strong> (${esc(c.client)})`],
  ['Code repository', `<code>${esc(repoName(c.code_repo))}</code>`],
  ['Memory repository', `<code>${esc(repoName(c.memory_repo))}</code>`],
  ['Default branch', `<code>${esc(c.default_branch)}</code>`],
  ['System', `Odoo ${esc(c.version)} ${esc(cap(c.edition))}`],
  ...(setOca ? [['OCA repositories before', ocaHtmlList(ocaEntries(c.oca_before))], ['OCA repositories now', ocaHtmlList(ocaEntries(oca.oca_repos))]]
    : [['OCA repositories', ocaHtmlList(ocaEntries(oca.oca_repos))]]),
  [added ? 'Added by' : setOca ? 'Changed by' : 'Deactivated by', esc(c.actor) + (c.login && c.login.toLowerCase() !== c.actor.toLowerCase() ? ` (n8n login ${esc(c.login)})` : '')],
]);
// Each OCA repository as checked on GitHub: it exists under OCA with a branch for the client's Odoo version.
const ocaChecks = (check?.oca_repos ?? check?.repos ?? []).map((r) => [`OCA/${esc(r.repo)}`,
  yes(r.branch, `Found, branch ${c.version}`, 'Not usable') + (r.latest ? ` current commit <code>${esc(ocaShort(r.latest))}</code>` : '')]);
// Enterprise clients: is Odoo Enterprise (this version) available to the Gate 2 checks? Information, not a refusal.
const ent = check?.enterprise;
const entRow = added && c.edition === 'enterprise' ? [['Odoo Enterprise for the checks', ent?.present
  ? badge('Available', C.ok, C.ok_soft) + ` branch ${esc(c.version)}` + (ent.commit ? ` <code>${esc(String(ent.commit).slice(0, 12))}</code>` : '')
  : badge('Not available', C.warn, C.warn_soft) + ' Runs are built and checked with Odoo Community only, so modules may not depend on Enterprise modules. To check with Enterprise, put a read-only token in secrets/odoo-enterprise/token on the runner (see secrets.example/README.md).' + (ent?.problem ? ` <span style="color:#6b7280">(${esc(ent.problem)})</span>` : '')]] : [];
// The client's glossary (the runner's glossary.facts): information, never a refusal. Somebody has to write it, so the email says how.
const g = added ? check?.glossary : null, todo = ['missing', 'empty'].includes(g?.state), left = (g?.examples ?? []).length;
const glossaryRow = !g ? [] : [["Client's glossary", g.state === 'missing' ? badge('Not there yet', C.warn, C.warn_soft) + ' See below.'
  : g.state === 'empty' ? badge('Not filled in yet', C.warn, C.warn_soft) + ' See below.'
  : g.state === 'unknown' ? badge('Not known', C.warn, C.warn_soft) + ` <code>${esc(g.path)}</code> in the memory repository could not be read (${esc(g.problem)}). Please look there yourself.`
  : badge('Found', C.ok, C.ok_soft) + (left ? ` Examples of the starter are still in it (${esc(g.examples.join(', '))}). The agent does not see them. ${link(g.url, 'Take them out on GitHub')}.` : '')]];
const glossaryHtml = !todo ? '' : `<div style="font-weight:600;margin:20px 0 8px">What to do next: the client's glossary</div>`
  + `<div style="margin:0 0 8px">The glossary says what the client's own words mean and what each one is in Odoo. The agent reads it in every run and uses these words in the design, on screens and in messages. `
  + `Runs work without it: the agent then asks when the meaning of a word changes the design.</div>`
  + `<ol style="margin:0 0 12px;padding-left:22px">`
  + (g.state === 'missing'
    ? `<li style="margin:0 0 6px">${link(g.url, 'Open the new file on GitHub')}. It is filled in with the starter. If it opens empty, name the file <code>${esc(g.path)}</code> and paste the text below.</li>`
    : `<li style="margin:0 0 6px">${link(g.url, 'Open the file on GitHub')} (<code>${esc(g.path)}</code> in the memory repository). If the table is gone, paste the text below.</li>`)
  + `<li style="margin:0 0 6px">Replace the two example rows with the client's own words, together with somebody who knows the client. Five to ten words are a good start. Example rows that stay as they are do not count.</li>`
  + `<li style="margin:0 0 6px">Commit it. The client's next run uses it.</li></ol>`
  + `<pre style="margin:0;padding:12px 14px;border-radius:8px;border:1px solid ${C.line};background:${C.bg};color:${C.ink};font-size:12px;line-height:1.5;white-space:pre-wrap;word-break:break-word">${esc(g.starter)}</pre>`;
const checks = added ? factsTable([
  ['GitHub App on the code repo', yes(check?.code_repo?.installed, 'Installed', 'Not installed') + ` ${check?.code_repo?.branch_exists ? 'branch ' + esc(c.default_branch) + ' found' : ''}`],
  ['GitHub App on the memory repo', yes(check?.memory_repo?.installed, 'Installed', 'Not installed')],
  ...ocaChecks, ...entRow, ...glossaryRow,
  ['Checked', check?.simulated ? badge('Simulated (automated test)', C.warn, C.warn_soft) : 'Live, against GitHub'],
]) + glossaryHtml : setOca && ocaChecks.length ? factsTable([...ocaChecks,
  ['Checked', check?.simulated ? badge('Simulated (automated test)', C.warn, C.warn_soft) : 'Live, against GitHub']]) : '';
const formNote = setOca ? '' : forms.updated.length
  ? `The Start a code run form now ${added ? 'lists' : 'no longer lists'} this client (${esc(forms.updated.join(', '))}).`
  : 'The Start a code run form could not be updated: run n8n/deploy.py to refresh its client list.';
const html = emailHtml({
  preheader: added ? `${c.display_name} can now start code runs.` : setOca ? `${c.display_name}: ${ocaTitle}.` : `${c.display_name} can no longer start code runs.`,
  kicker: 'Clients', title: added ? 'Client added' : setOca ? ocaTitle : 'Client deactivated',
  intro: (added ? 'A client was registered. Runs can be started for it from now on.'
    : update ? "An admin moved this client's OCA repositories to other commits. New runs read, install and test these commits. Runs already started keep theirs. Production must run the same commits before a change built on them is released."
    : setOca ? "The client's OCA repositories changed. Each one is fixed at its commit until an admin uses the Update OCA versions form. New runs use the new list: the agent may read these repositories and its modules may depend on their modules, which Gate 2 installs with them. Runs already started keep the list they started with. The shared OCA library fetches new repositories now."
    : 'This client was deactivated. Runs already started go on; new runs cannot be started for it. Its history is kept.') + (formNote ? ' ' + formNote : ''),
  facts, body: (oca.changes.length && !added ? `<div style="font-weight:600;margin:16px 0 8px">What changed</div>` + ocaChangesTable(oca.changes) + '<div style="height:12px"></div>' : '') + checks,
  cta: '', ctaNote: '',
  footer: 'Sent by the code-automation framework (CA – clients). The client register is the ca_clients data table in n8n.',
});
return [{ json: { to: emailsOf([/@/.test(c.actor) ? c.actor : '', ...c.admins]).join(', '),
  subject: `[Clients] ${added ? 'Client added' : setOca ? ocaTitle : 'Client deactivated'}: ${c.display_name} (${c.client})`, html } }];
"""


def build_clients(target):
    wf = WF("ca-clients", WF_CLIENTS, "CA – clients", target)
    wf.note("Note: clients", (-60, -640), (
        "## CA – clients\n"
        "The client register (data table ca_clients). An admin adds a client once its GitHub side is ready: the "
        "Code automation GitHub App is installed on the client's code repo and on its memory repo.\n\n"
        "1. **Form** (people, admins only: ca_settings.admin_emails) → calls the API below and shows its answer.\n"
        "2. **API** (header X-CA-Admin-Token): checks the request, asks the runner whether the app can reach both "
        "repos (and whether each OCA repository has a branch for the client's Odoo version), saves the client, has "
        "the OCA library fetch its "
        "OCA repositories, writes the new client list into the intake form(s), emails the admins.\n"
        "3. **Change OCA repositories** (form, admins; API action set_oca): replaces a client's OCA list after the "
        "same GitHub check. Each repository is fixed at one commit: the one typed with it, or the current one.\n"
        "4. **Update OCA versions** (form, admins; API action update_oca): the only way to move those commits. Logged in "
        "ca_client_events, emailed.\n\n"
        "No secret is entered or stored: GitHub access is the app's.\n\n"
        "Generated by `n8n/build_workflows.py`: change the script, not this canvas."), width=620, height=360)
    # ---- the form (people)
    wf.add("Add a client form", "n8n-nodes-base.formTrigger", 2.6, {
        "authentication": "n8nUserAuth",
        "formTitle": "Add a client",
        "formDescription": "Registers a client so code runs can be started for it. Before you start, install the "
                           "Code automation GitHub App on the client's code repository and on its memory repository. "
                           "Each OCA repository is fixed at one commit: its current one, or the full commit you type after its name "
                           "and an @ (the one the client's production runs). Admins only.",
        "formFields": {"values": [
            EMAIL_FIELD,
            {"fieldLabel": "Client name", "fieldName": "display_name", "fieldType": "text", "requiredField": True,
             "placeholder": "e.g. Acme Sdn Bhd"},
            {"fieldLabel": "Short name", "fieldName": "client", "fieldType": "text", "requiredField": True,
             "placeholder": "e.g. acme (lowercase letters, digits and hyphens)"},
            {"fieldLabel": "Code repository", "fieldName": "code_repo", "fieldType": "text", "requiredField": True,
             "placeholder": "owner/repository, e.g. acme-co/acme-odoo-addons"},
            {"fieldLabel": "Memory repository", "fieldName": "memory_repo", "fieldType": "text", "requiredField": True,
             "placeholder": "owner/repository, e.g. our-company/memory-acme"},
            {"fieldLabel": "Default branch, optional", "fieldName": "default_branch", "fieldType": "text",
             "requiredField": False, "placeholder": "main (runs start from this branch)"},
            {"fieldLabel": "Odoo version", "fieldName": "version", "fieldType": "dropdown", "requiredField": True,
             "defaultValue": ODOO_VERSIONS[0], "fieldOptions": {"values": [{"option": v} for v in ODOO_VERSIONS]}},
            {"fieldLabel": "Edition", "fieldName": "edition", "fieldType": "dropdown", "requiredField": True,
             "defaultValue": "Community", "fieldOptions": {"values": [{"option": "Community"}, {"option": "Enterprise"}]}},
            {"fieldLabel": "OCA repositories, optional", "fieldName": "oca_repos", "fieldType": "text",
             "requiredField": False,
             "placeholder": "e.g. partner-contact, server-ux@<full commit>"},
        ]},
        "responseMode": "onReceived",
        "options": {"path": ADD_CLIENT_PATH, "buttonLabel": "Check and add the client", "appendAttribution": False,
                    "includeUserInOutput": True, "customCss": FORM_CSS},
    }, (0, -200), webhookId=nid("ca-clients", "form/webhook"),
        notes="Only people logged in to n8n can open it; only n8n logins in ca_settings.admin_emails may add a client. The email field says who it was.")
    wf.add("Change OCA repositories form", "n8n-nodes-base.formTrigger", 2.6, {
        "authentication": "n8nUserAuth",
        "formTitle": "Change a client's OCA repositories",
        "formDescription": "Sets the OCA repositories a client runs in production (github.com/OCA, on the client's "
                           "Odoo version: 16.0 or 20.0). The "
                           "agent may read only these, and the client's modules may depend only on their modules. "
                           "The new list applies to new runs. Leave the list empty to remove them all. A new repository is fixed "
                           "at its current commit, or at the full commit you type after its name and an @. Repositories the client "
                           "has already keep their commit (to move it: Update OCA versions). Admins only.",
        "formFields": {"values": [
            EMAIL_FIELD,
            {"fieldLabel": "Short name", "fieldName": "client", "fieldType": "text", "requiredField": True,
             "placeholder": "the client's short name, e.g. acme"},
            {"fieldLabel": "OCA repositories", "fieldName": "oca_repos", "fieldType": "text", "requiredField": False,
             "placeholder": "e.g. partner-contact, server-ux (the whole list: it replaces the current one)"},
        ]},
        "responseMode": "onReceived",
        "options": {"path": CLIENT_OCA_PATH, "buttonLabel": "Check and save", "appendAttribution": False,
                    "includeUserInOutput": True, "customCss": FORM_CSS},
    }, (0, -420), webhookId=nid("ca-clients", "oca-form/webhook"),
        notes="Admins only (ca_settings.admin_emails). Each repository is checked on GitHub (it exists under OCA with "
              "a branch for the client's Odoo version) before the list is saved; the shared OCA library then "
              "fetches the new ones.")
    wf.add("Update OCA versions form", "n8n-nodes-base.formTrigger", 2.6, {
        "authentication": "n8nUserAuth",
        "formTitle": "Update a client's OCA versions",
        "formDescription": "Each OCA repository of a client is fixed at one commit, and every run reads, installs and tests that commit. "
                           "Here you move it: to the commit the client's production runs (type the repository, an @ and the full commit), "
                           "or to the current one on GitHub (type the repository alone; leave the list empty to move them all). The new "
                           "commits apply to new runs. Old and new commits are logged and emailed. Admins only.",
        "formFields": {"values": [
            EMAIL_FIELD,
            {"fieldLabel": "Short name", "fieldName": "client", "fieldType": "text", "requiredField": True,
             "placeholder": "the client's short name, e.g. acme"},
            {"fieldLabel": "OCA repositories, optional", "fieldName": "oca_repos", "fieldType": "text", "requiredField": False,
             "placeholder": "empty: all, or e.g. partner-contact@<full commit>"},
        ]},
        "responseMode": "onReceived",
        "options": {"path": UPDATE_OCA_PATH, "buttonLabel": "Check and update", "appendAttribution": False,
                    "includeUserInOutput": True, "customCss": FORM_CSS},
    }, (0, -860), webhookId=nid("ca-clients", "update-oca-form/webhook"),
        notes="Admins only (ca_settings.admin_emails). The only way to move the commit of an OCA repository a client has: "
              "the weekly sync never does. Each commit is checked on GitHub (on the branch of the client's Odoo version) first.")
    code(wf, "Read the form", (240, -200), """
// The person is the company email typed on the form (the n8n login may be shared); the login decides who may use the form.
const f = $input.first().json;
const person = { email: f.email ?? '', login: f.user?.email ?? '' };
if ($('Update OCA versions form').isExecuted)
  return [{ json: { action: 'update_oca', client: f.client, oca_repos: f.oca_repos ?? '', ...person } }];
if ($('Change OCA repositories form').isExecuted)
  return [{ json: { action: 'set_oca', client: f.client, oca_repos: f.oca_repos ?? '', ...person } }];
return [{ json: { action: 'add', display_name: f.display_name, client: f.client, code_repo: f.code_repo, memory_repo: f.memory_repo,
  default_branch: f.default_branch ?? '', version: f.version, edition: String(f.edition ?? '').toLowerCase(),
  oca_repos: f.oca_repos ?? '', ...person } }];
""")
    read_settings(wf, "Read settings (form)", (480, -200))
    if_true(wf, "Admin?", (720, -200), "={{ String($json.admin_emails || $json.approver_email || '').toLowerCase()"
            ".split(/[;,\\s]+/).includes(String($('Read the form').first().json.login).toLowerCase()) }}")
    wf.add("Send to the clients API", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{SELF}/webhook/{CLIENTS_API_PATH}", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($('Read the form').first().json) }}",
        "options": {"timeout": 120000, "response": {"response": {"fullResponse": True, "neverError": True}}}},
        (960, -260), credentials=CA_ADMIN, onError="continueRegularOutput")
    form_done = {"operation": "completion", "respondWith": "text",
                 "options": {"customCss": FORM_CSS, "appendAttribution": False}}
    wf.add("Show the result", "n8n-nodes-base.form", 2.5, {**form_done,
        "completionTitle": "={{ $json.body?.ok ? ({ add: 'Client added', set_oca: 'OCA repositories saved', update_oca: 'OCA versions updated' }[$json.body.action] ?? 'Done') : ({ set_oca: 'The OCA repositories were not changed', update_oca: 'The OCA versions were not changed' }[$('Read the form').first().json.action] ?? 'The client was not added') }}",
        "completionMessage": "={{ $json.body?.ok ? $json.body.message : ($json.body?.errors ?? [$json.error?.message ?? 'No answer from the clients API.']).map((e) => '• ' + e).join('\\n') }}"},
        (1200, -260), webhookId=nid("ca-clients", "result/webhook"))
    wf.add("Not allowed", "n8n-nodes-base.form", 2.5, {**form_done,
        "completionTitle": "Only admins can change clients",
        "completionMessage": "={{ 'You are signed in as ' + ($('Read the form').first().json.login || 'an unknown user') + ', which is not in ca_settings.admin_emails. Ask an admin to make the change, or to add you as an admin.' }}"},
        (960, -100), webhookId=nid("ca-clients", "denied/webhook"))
    wf.chain("Add a client form", "Read the form", "Read settings (form)", "Admin?")
    wf.link("Change OCA repositories form", "Read the form")
    wf.link("Update OCA versions form", "Read the form")
    wf.link("Admin?", "Send to the clients API", 0)
    wf.link("Admin?", "Not allowed", 1)
    wf.link("Send to the clients API", "Show the result")

    # ---- the API (systems, tests, and the form above)
    webhook(wf, "Clients API", (0, 300), CLIENTS_API_PATH, "POST", "responseNode", auth=CA_ADMIN,
            notes="POST {action: add | deactivate | set_oca | update_oca, client, display_name, code_repo, memory_repo, default_branch, "
                  "version, edition, oca_repos, actor}. Header X-CA-Admin-Token. Answers 201 added, 200 deactivated, 400/404/409 "
                  "with the reasons, 422 when the GitHub App cannot reach a repo, 502/503 when that cannot be checked.")
    read_clients(wf, "Read clients", (240, 300))
    read_settings(wf, "Read settings", (480, 300))
    code(wf, "Check the request", (720, 300), PEOPLE_JS + OCA_JS + CLIENTS_CHECK_JS % {"versions": json.dumps(ODOO_VERSIONS)})
    switch(wf, "What to do", (960, 300), "={{ $json.ok ? $json.action : 'refuse' }}", ["add", "deactivate", "set_oca", "update_oca", "refuse"])
    respond(wf, "Refuse the request", (1680, 600), "={{ JSON.stringify({ ok: false, errors: $json.errors }) }}",
            "={{ $json.status }}", content_type="application/json")
    wf.add("Check GitHub access", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{RUNNER}/clients/check", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify({ code_repo: $json.code_repo, memory_repo: $json.memory_repo, "
                    "default_branch: $json.default_branch, oca_repos: $json.oca_repos, version: $json.version, "
                    "edition: $json.edition, ...($json.simulate ? { simulate: $json.simulate } : {}) }) }}",
        "options": {"timeout": 90000, "response": {"response": {"fullResponse": True, "neverError": True}}}},
        (1200, 200), credentials=CODE_RUNNER, onError="continueRegularOutput",
        notes="The runner asks GitHub, as the app: is it installed on both repos with the permissions runs need, is "
              "the code repo's default branch there, is neither repo archived; and is each OCA repository on "
              "github.com/OCA with a branch for the client's Odoo version. For an Enterprise client it also says "
              "whether Odoo Enterprise is available to the checks (information, never a refusal).")
    code(wf, "Read the check", (1440, 200), """
const r = $input.first().json;
const status = Number(r.statusCode) || 0, body = r.body && typeof r.body === 'object' ? r.body : {};
if (status === 200 && body.ok) return [{ json: { ok: true, check: body } }];
const errors = status === 200 ? body.problems
  : status === 503 ? [`The GitHub App is not ready on the runner: ${body.error ?? 'not set up'}.`]
  : [`GitHub access could not be checked${status ? ` (HTTP ${status})` : ''}: ${body.error ?? r.error?.message ?? 'no answer from the runner'}.`];
return [{ json: { ok: false, status: status === 200 ? 422 : status === 503 ? 503 : 502, errors, check: body } }];
""")
    if_true(wf, "Access confirmed?", (1680, 200), "={{ $json.ok }}")
    c = "$('Check the request').first().json"
    insert(wf, "Save the client", (2640, 160), "ca_clients", {
        **{k: f"={{{{ {c}.{k} }}}}" for k in ("client", "display_name", "code_repo", "memory_repo", "default_branch",
                                             "system", "version", "edition")},
        "oca_repos": "={{ $('OCA commits').first().json.oca_repos.join(', ') }}",
        "active": "={{ true }}", "added_by": f"={{{{ {c}.actor }}}}", "added_at": "={{ $now.toISO() }}",
        "changed_by": f"={{{{ {c}.actor }}}}", "changed_at": "={{ $now.toISO() }}"})
    wf.add("Deactivate the client", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "update", "dataTableId": table("ca_clients"), "matchType": "allConditions",
        "filters": row_filter("client", f"={{{{ {c}.client }}}}"),
        "columns": mapping("ca_clients", {"active": "={{ false }}", "changed_by": f"={{{{ {c}.actor }}}}",
                                          "changed_at": "={{ $now.toISO() }}"}), "options": {}}, (1200, 400))
    # set_oca: each repository checked on GitHub (none to check when the list is emptied), then saved
    if_true(wf, "Any OCA repositories to check?", (1200, 560), "={{ $json.oca_repos.length > 0 }}")
    wf.add("Check the OCA repositories", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{RUNNER}/refs/check", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify({ repos: $json.oca_repos, version: $json.version, ...($json.simulate ? { simulate: true } : {}) }) }}",
        "options": {"timeout": 90000, "response": {"response": {"fullResponse": True, "neverError": True}}}},
        (1440, 500), credentials=CODE_RUNNER, onError="continueRegularOutput",
        notes="The runner asks GitHub whether each repository exists under OCA with a branch for the client's Odoo "
              "version (16.0 or 20.0).")
    code(wf, "Read the OCA check", (1680, 500), """
const r = $input.first().json;
const status = Number(r.statusCode) || 0, body = r.body && typeof r.body === 'object' ? r.body : {};
if (status === 200 && body.ok) return [{ json: { ok: true, check: body } }];
const errors = status === 200 ? body.problems
  : [`The OCA repositories could not be checked${status ? ` (HTTP ${status})` : ''}: ${body.error ?? r.error?.message ?? 'no answer from the runner'}.`];
return [{ json: { ok: false, status: status === 200 ? 422 : 502, errors, check: body } }];
""")
    if_true(wf, "OCA repositories found?", (1920, 500), "={{ $json.ok }}")
    # one place decides what is saved: every repository with its commit, for a new client, a new list and an update alike
    code(wf, "OCA commits", (2160, 300), OCA_JS + """
// Every repository gets its commit here: the one typed; else, except for an update, the one the client has; else the current
// one, as GitHub just gave it. Runs, the library, the email and the log all use this list.
const c = $('Check the request').first().json;
const check = $('Read the check').isExecuted ? $('Read the check').first().json.check
  : $('Read the OCA check').isExecuted ? $('Read the OCA check').first().json.check : null;
const current = (repo) => (check?.oca_repos ?? check?.repos ?? []).find((r) => r.repo === repo)?.commit ?? '';
const typed = ocaEntries(c.oca_repos), before = ocaEntries(c.oca_before);
const had = (repo) => before.find((e) => e.repo === repo)?.commit ?? '';
const update = c.action === 'update_oca';
const now = update ? before.map((e) => { const t = typed.find((x) => x.repo === e.repo); return t ? { repo: e.repo, commit: t.commit || current(e.repo) } : e; })
  : typed.map((e) => ({ repo: e.repo, commit: e.commit || had(e.repo) || current(e.repo) }));
const changes = ocaChanges(before, now);
const same = update && !changes.length;
return [{ json: { action: c.action, client: c.client, oca_repos: ocaWords(now), changes, ok: !same, status: 409,
  errors: same ? [`Nothing to update: ${ocaPlain(now)}. The client is at these commits already.`] : [] } }];
""")
    switch(wf, "What to save", (2400, 300), "={{ !$json.ok ? 'nothing' : $json.action === 'add' ? 'client' : 'list' }}", ["client", "list", "nothing"])
    code(wf, "OCA changes to log", (2880, 620), """
const c = $('Check the request').first().json, d = $('OCA commits').first().json;
const how = { add: 'With the new client.', set_oca: 'Change OCA repositories.', update_oca: 'Update OCA versions.' }[c.action];
return d.changes.map((x) => ({ json: { client: c.client, at: $now.toISO(), ...x, actor: c.actor, run_id: '', detail: how } }));
""")
    insert(wf, "Log the OCA changes", (3120, 620), "ca_client_events",
           {k: f"={{{{ $json.{k} }}}}" for k, _ in TABLES["ca_client_events"]}, onError="continueRegularOutput")
    wf.add("Save the OCA list", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "update", "dataTableId": table("ca_clients"), "matchType": "allConditions",
        "filters": row_filter("client", f"={{{{ {c}.client }}}}"),
        "columns": mapping("ca_clients", {"oca_repos": "={{ $('OCA commits').first().json.oca_repos.join(', ') }}",
                                          "changed_by": f"={{{{ {c}.actor }}}}", "changed_at": "={{ $now.toISO() }}"}),
        "options": {}}, (2640, 420))
    if_true(wf, "Fetch OCA repositories?", (2880, 200), "={{ $('OCA commits').first().json.oca_repos.length > 0 }}",
            notes="A new client with OCA repositories, or a changed list: the shared OCA library fetches them now "
                  "(in the background), so the first run does not wait for it.")
    wf.add("Fetch the OCA repositories", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{RUNNER}/refs/sync", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": f"={{{{ JSON.stringify({{ repos: $('OCA commits').first().json.oca_repos, version: {c}.version, wait: false, "
                    f"...({c}.simulate ? {{ simulate: true }} : {{}}) }}) }}}}",
        "options": {"timeout": 30000, "response": {"response": {"fullResponse": True, "neverError": True}}}},
        (3120, 120), credentials=CODE_RUNNER, onError="continueRegularOutput",
        notes="If the fetch cannot start now, the weekly sync or the client's next run fetches the repositories.")
    read_clients(wf, "Read clients now", (3360, 260))
    code(wf, "Intake workflows", (3600, 260), f"""
// Both layouts' intake forms (whichever are deployed on this n8n) get the new client list.
return {json.dumps([WF_CODE_RUN, WF_ALL_IN_ONE])}.map((id) => ({{ json: {{ id }} }}));
""")
    wf.add("Read the intake workflow", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "GET", "url": f"={SELF}/api/v1/workflows/{{{{ $json.id }}}}", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth",
        "options": {"timeout": 30000, "response": {"response": {"fullResponse": True, "neverError": True}}}},
        (3840, 260), credentials=N8N_API, onError="continueRegularOutput")
    code(wf, "Set the client list", (4080, 260), f"""
// The intake form's Client field lists every active client as 'Name (key)'. A layout not deployed here is skipped.
const rows = $('Read clients now').all().map((i) => i.json).filter((r) => r?.client && r.active !== false);
const labels = rows.map((r) => `${{r.display_name || r.client}} (${{r.client}})`).sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
const out = [];
for (const item of $input.all()) {{
  const w = item.json.body;
  if (item.json.statusCode !== 200 || !Array.isArray(w?.nodes)) continue;
  let n = 0;
  for (const node of w.nodes) {{
    if (node.type !== 'n8n-nodes-base.formTrigger' || !node.name.endsWith('Intake form')) continue;
    for (const f of node.parameters?.formFields?.values ?? []) {{
      if (f.fieldName !== 'client') continue;
      f.fieldOptions = {{ values: (labels.length ? labels : [{json.dumps(CLIENT_PLACEHOLDER)}]).map((option) => ({{ option }})) }};
      delete f.defaultValue;
      n++;
    }}
  }}
  if (n) out.push({{ json: {{ id: w.id, name: w.name, body: {{ name: w.name, nodes: w.nodes, connections: w.connections, settings: w.settings }} }} }});
}}
if (!out.length) throw new Error('No intake form could be read through the n8n API: check that the "n8n API" credential holds a valid API key, then run n8n/deploy.py to refresh the client list.');
return out;
""")
    wf.add("Update the intake workflow", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "PUT", "url": f"={SELF}/api/v1/workflows/{{{{ $json.id }}}}", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.body) }}",
        "options": {"timeout": 60000, "response": {"response": {"fullResponse": True, "neverError": True}}}},
        (4320, 260), credentials=N8N_API, onError="continueRegularOutput",
        notes="A published workflow stays published; runs waiting in it keep their own copy and are not affected.")
    code(wf, "Forms refreshed", (4560, 260), """
const sent = $('Set the client list').all().map((i) => i.json);
const res = $input.all().map((i) => i.json);
const updated = [], failed = [];
sent.forEach((w, k) => (res[k]?.statusCode === 200 ? updated : failed).push(w.name));
return [{ json: { updated, failed } }];
""")
    code(wf, "Compose the email", (4800, 260), OCA_JS + OCA_HTML_JS + CLIENTS_EMAIL_JS, lib=True)
    email(wf, "Email the admins", (5040, 260), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}",
          f"={{{{ {c}.sender }}}}")
    code(wf, "Result", (5280, 260), OCA_JS + f"""
const c = {c};
const forms = $('Forms refreshed').first().json;
const added = c.action === 'add', update = c.action === 'update_oca', setOca = c.action === 'set_oca' || update;
const saved = added || setOca ? $('OCA commits').first().json : {{ oca_repos: c.oca_repos, changes: [] }};
const oca = (list) => ocaPlain(ocaEntries(list));
const told = `A confirmation email was sent to ${{/@/.test(c.actor) ? c.actor + ' and ' : ''}}the admins.`;
const message = added
  ? `${{c.display_name}} (${{c.client}}) is registered and can be chosen on the Start a code run form.${{saved.oca_repos.length ? ` OCA repositories: ${{oca(saved.oca_repos)}}.` : ''}} ${{told}}`
  : update ? `${{c.display_name}} (${{c.client}}): ${{saved.changes.map((x) => `${{x.repo}} moved from ${{ocaShort(x.commit_before) || 'no fixed commit'}} to ${{ocaShort(x.commit_after)}}`).join(', ')}}. New runs use the new commits; runs already started keep theirs. ${{told}}`
  : setOca ? `${{c.display_name}} (${{c.client}}): OCA repositories are now ${{oca(saved.oca_repos)}} (were ${{oca(c.oca_before)}}). New runs use them. ${{told}}`
  : `${{c.display_name}} (${{c.client}}) is deactivated: new runs cannot be started for it. ${{told}}`;
const check = added ? $('Read the check').first().json.check : setOca && $('Read the OCA check').isExecuted ? $('Read the OCA check').first().json.check : null;
return [{{ json: {{ ok: true, action: c.action, client: c.client, message, oca_repos: saved.oca_repos, oca_changes: saved.changes, forms_updated: forms.updated,
  forms_failed: forms.failed, check, status: added ? 201 : 200 }} }}];
""")
    respond(wf, "Answer", (5520, 260), "={{ JSON.stringify($json) }}", "={{ $json.status }}", content_type="application/json")
    wf.chain("Clients API", "Read clients", "Read settings", "Check the request", "What to do")
    wf.link("What to do", "Check GitHub access", 0)
    wf.link("What to do", "Deactivate the client", 1)
    wf.link("What to do", "Any OCA repositories to check?", 2)
    wf.link("What to do", "Any OCA repositories to check?", 3)
    wf.link("What to do", "Refuse the request", 4)
    wf.chain("Check GitHub access", "Read the check", "Access confirmed?")
    wf.link("Access confirmed?", "OCA commits", 0)
    wf.link("Access confirmed?", "Refuse the request", 1)
    wf.link("Any OCA repositories to check?", "Check the OCA repositories", 0)
    wf.link("Any OCA repositories to check?", "OCA commits", 1)
    wf.chain("Check the OCA repositories", "Read the OCA check", "OCA repositories found?")
    wf.link("OCA repositories found?", "OCA commits", 0)
    wf.link("OCA commits", "What to save")
    wf.link("What to save", "Save the client", 0)
    wf.link("What to save", "Save the OCA list", 1)
    wf.link("What to save", "Refuse the request", 2)
    wf.link("Save the client", "OCA changes to log")
    wf.link("Save the OCA list", "OCA changes to log")
    wf.link("OCA changes to log", "Log the OCA changes")
    wf.link("OCA repositories found?", "Refuse the request", 1)
    wf.link("Save the client", "Fetch OCA repositories?")
    wf.link("Save the OCA list", "Fetch OCA repositories?")
    wf.link("Fetch OCA repositories?", "Fetch the OCA repositories", 0)
    wf.link("Fetch OCA repositories?", "Read clients now", 1)
    wf.link("Fetch the OCA repositories", "Read clients now")
    wf.link("Deactivate the client", "Read clients now")
    wf.chain("Read clients now", "Intake workflows", "Read the intake workflow", "Set the client list",
             "Update the intake workflow", "Forms refreshed", "Compose the email", "Email the admins", "Result", "Answer")
    return wf.done({"errorWorkflow": WF_ERROR, "saveDataSuccessExecution": "none", "saveDataErrorExecution": "all"})


# ================================================================ runs whose execution ended in n8n (part of CA – scheduler)

STATUS_STOPPED, STATUS_LOST = "stopped", "closed by an admin"

# n8n's answers about a run, read the same way everywhere. "canceled" is what n8n says of an execution stopped by hand, but
# also of one that reached n8n's own time limit or was running when n8n shut down, so the texts say "stopped in n8n".
N8N_SAYS_JS = r"""
const statusOf = (r) => Number(r?.statusCode) || 0;
// Why n8n cannot be asked, or '' when it can. r: the answer to GET /workflows/<the code run>. n8n answers 404 for every
// execution when its key may not see the workflow, so this is asked first: a run is never taken for deleted because of the key.
function accessProblem(r) {
  const s = statusOf(r);
  if (s === 200) return '';
  if ([401, 403].includes(s)) return `n8n refuses the API key (HTTP ${s}).`;
  if (s === 404) return "n8n's API does not show the code run workflow to this API key (HTTP 404).";
  return `n8n's API could not be reached (${s ? `HTTP ${s}` : errText(r?.error ?? 'no answer').slice(0, 200)}).`;
}
// The execution that waits at the run's gate: after a Retry in n8n it is another one than the run started with.
const executionsOf = (row) => [...new Set([String(row.execution_id ?? ''), (String(row.pending_gate ? row.resume_url ?? '' : '').match(/\/webhook-waiting\/(\d+)/) ?? [])[1] ?? ''])].filter((x) => /^\d+$/.test(x));
// One execution: active | canceled | lost | unknown
function executionState(r) {
  const s = statusOf(r), status = String(r?.body?.status ?? '');
  if (s === 404) return { state: 'lost', why: "n8n no longer has this run's execution (deleted)" };
  if (s !== 200 || !status) return { state: 'unknown', why: accessProblem(r) || "n8n's answer about the execution was not understood." };
  if (['running', 'waiting', 'new', 'unknown'].includes(status)) return { state: 'active' };
  if (status === 'canceled') return { state: 'canceled', at: r.body.stoppedAt ?? '' };
  return { state: 'lost', why: status === 'success' ? "The run's execution ended in n8n without closing the run" : `The run's execution ended in n8n with status "${status}"` };
}
const whereOf = (row) => row.pending_gate ? `while it waited at ${GATE_NAMES[row.pending_gate] ?? row.pending_gate}` : `during the ${row.stage || 'first'} stage`;
const closingOf = (row) => { try { return JSON.parse(row?.closing || 'null'); } catch (e) { return null; } };
const nowOf = (body) => { const d = body?.as_of ? toDT(body.as_of) : $now; if (!d) throw new Error(`as_of is not a date: ${body.as_of}`); return d; };
"""

# Is there a run to ask n8n about at all?
STOP_FIRST_LOOK_JS = N8N_SAYS_JS + r"""
const b = $('Close a stopped run').first().json.body ?? {};
const row = $('Find the stopped run').first().json;
const now = nowOf(b);
const answer = (code, state, message) => [{ json: { go: 'answer', code, state, message } }];
if (!row?.run_id) return answer(404, 'not found', `There is no run ${String(b.run_id ?? '').slice(0, 40)}.`);
if (!String(row.n8n_execution ?? '').includes('/workflow/__CODE_RUN__/')) return answer(409, 'other layout', `Run ${row.run_id} belongs to the other layout of the workflows.`);
const c = closingOf(row);
if (row.finished_at) {
  if (!c) return answer(200, 'closed', `Run ${row.run_id} is closed already (${row.status}).`);
  // closed, but its email is not sent yet: the mail server failed, or n8n went down in the middle of it
  // the check that closed the run writes its history first, so it gets two minutes to send the email itself
  const busy = c.state === 'sending' ? now.diff(toDT(c.at), 'minutes').minutes < 15 : !c.tried && now.diff(toDT(row.finished_at), 'minutes').minutes < 2;
  return busy ? answer(200, 'closed', `Run ${row.run_id} is closed; its closing email is being sent.`) : [{ json: { go: 'send', run_id: row.run_id } }];
}
const ids = executionsOf(row);
if (!ids.length) return answer(409, 'unknown', `Run ${row.run_id} has no execution number, so n8n cannot be asked about it.`);
return [{ json: { go: 'ask', run_id: row.run_id, execution: ids[0], waiting: ids[1] ?? ids[0] } }];
"""

STOP_VERDICT_JS = N8N_SAYS_JS + r"""
// Closed only when n8n itself says that the execution was stopped. A slow or waiting run is "waiting" or "running" there,
// however long it takes. An execution that is gone or crashed is closed only when an admin asks for it (closed_by).
const b = $('Close a stopped run').first().json.body ?? {};
const row = $('Find the stopped run').first().json;
const now = nowOf(b);
const answer = (code, state, message) => [{ json: { go: 'answer', code, state, message } }];
const unknown = (why) => answer(503, 'unknown', `${why} Nothing was closed.`);
const problem = accessProblem($('May n8n be asked?').first().json);
if (problem) return unknown(problem);
const states = [$("The run's execution").first().json, $('The execution at the gate').first().json].map(executionState);
if (states.some((s) => s.state === 'active')) return answer(409, 'open', `n8n still has run ${row.run_id} ${row.pending_gate ? 'waiting' : 'at work'}, so it was not closed. Stop its execution in n8n first; the run then closes by itself within minutes.`);
const silent = states.find((s) => s.state === 'unknown');
if (silent) return unknown(silent.why);
// n8n's Retry goes on with the run in a new execution (retryOf: the one it repeats, which can be a retry itself).
const lists = [$('Executions at work').first().json, $('Executions waiting').first().json, $('Latest executions').first().json];
if (lists.some((r) => statusOf(r) !== 200 || !Array.isArray(r.body?.data))) return unknown("n8n's list of executions could not be read.");
const all = new Map(lists.flatMap((r) => r.body.data).map((e) => [String(e.id), e]));
const mine = new Set(executionsOf(row));
for (const e of lists.slice(0, 2).flatMap((r) => r.body.data)) {
  let x = e;
  for (let n = 0; x?.retryOf && n < 50; n++) {
    if (mine.has(String(x.retryOf))) return answer(409, 'open', `Run ${row.run_id} goes on in n8n: its execution was started again with Retry (${e.id}), so it was not closed.`);
    const before = all.get(String(x.retryOf));
    if (!before && [...mine].some((id) => Number(id) < Number(x.retryOf))) return unknown(`Execution ${e.id} is a retry of ${x.retryOf}, which n8n did not list, so it could belong to this run.`);
    x = before;
  }
}
const canceled = states.find((s) => s.state === 'canceled');
if (canceled) return [{ json: { go: 'close', kind: 'stopped', run_id: row.run_id, now: now.toISO(), stopped_at: canceled.at, by: '', why: '' } }];
const why = states.find((s) => s.state === 'lost').why, by = String(b.closed_by ?? '').trim();
if (!by) return answer(409, 'lost', `${why}. An admin closes this run with the Close a lost run form.`);
return [{ json: { go: 'close', kind: 'lost', run_id: row.run_id, now: now.toISO(), stopped_at: '', by, why } }];
"""

STOP_RECORD_JS = N8N_SAYS_JS + r"""
// What the runner did with the run's stages, and the run's last record: status, cost, branch and pull request.
const v = $('What n8n says').first().json;
const row = $('Find the stopped run').first().json;
const r = $('Stop it on the runner').first().json;
const known = $input.all().map((i) => i.json).filter((e) => e?.run_id);
const old = closingOf(row), now = toDT(v.now), since = old?.since ?? v.now;
const answered = statusOf(r) === 200 && Array.isArray(r.body?.jobs), working = answered ? (r.body.working ?? []) : [];
const waited = now.diff(toDT(since), 'minutes').minutes;
if ((!answered || working.length) && waited < 60) {
  // the next check (5 minutes) asks again; nothing is lost meanwhile: reminders stop and the links say why
  return [{ json: { go: 'wait', run_id: row.run_id, closing: JSON.stringify({ state: 'stopping', since, kind: v.kind, by: v.by }), code: 202, state: 'stopping',
    message: `Run ${row.run_id} was stopped in n8n. ${answered ? 'The runner is still ending its stage' : 'The runner does not answer yet'}; the run closes when that is done.` } }];
}
const n8nHas = new Set(known.filter((e) => e.kind === 'stage result' && e.outcome !== 'no result').map((e) => e.request_id));
const jobs = (answered ? r.body.jobs : []).filter((j) => !n8nHas.has(j.request_id));
const sent = known.filter((e) => e.kind === 'stage sent').at(-1);
const underWay = !!sent && !known.some((e) => e.kind === 'stage result' && e.request_id === sent.request_id);
const notes = [];
let cost = Number(row.cost_usd) || 0, minutes = Number(row.agent_minutes) || 0, open = false;
let { branch, commit, pr_url, runner_versions, build_checks_each } = row;
if (!runner_versions) for (const e of known.filter((x) => x.kind === 'stage result' && x.outcome !== 'refused')) {
  runner_versions = addVersion(runner_versions, '', e.stage);                      // stages from before the version was recorded
  if (e.stage === 'build') build_checks_each = addBuildChecks(build_checks_each);
}
const byStage = new Map(String(row.cost_by_stage ?? '').split(' · ').map((x) => x.match(/^(\S+) ([\d.]+)$/)).filter(Boolean).map((m) => [m[1], Number(m[2])]));
for (const j of jobs) {
  const usd = Number(j.cost_usd) || 0;
  cost += usd; minutes += (Number(j.duration_seconds) || 0) / 60;
  if (usd || byStage.has(j.stage)) byStage.set(j.stage, (byStage.get(j.stage) ?? 0) + usd);
  if (j.started_at) {
    runner_versions = addVersion(runner_versions, j.runner_version, j.stage);
    if (j.stage === 'build') build_checks_each = addBuildChecks(build_checks_each, j.agent_checks);
  }
  branch = j.branch || branch; commit = j.commit || commit; pr_url = j.pull_request || pr_url;
  if (!j.stopped && j.state !== 'running') notes.push(`The ${j.stage} stage had just ended (${j.status === 'done' ? 'done' : j.status === 'needs_input' ? 'with questions' : 'failed'}) when the run was stopped. Its cost, branch and pull request are in this record.`);
  else if (j.state === 'running') { open = true; notes.push(`The runner could not end the ${j.stage} stage within an hour. An admin should look at the runner: the stage may still cost money.`); }
  else if (!j.started_at) notes.push(`The ${j.stage} stage was still in the queue. It never started and cost nothing.`);
  else {
    open = open || !j.cost_complete;
    notes.push(`The ${j.stage} stage was at work and was stopped.` + (j.cost_complete ? '' : ' What its last step cost is not known, because Claude reports a cost only when a step ends.')
      + (j.push_unsure ? ' It was pushing to GitHub at that moment, so the branch may or may not have its last commit.' : ''));
  }
}
if (!answered) {
  if (underWay) open = true;
  notes.push(`The runner did not answer for an hour${underWay ? `, so the ${sent.stage} stage could not be stopped and may still cost money` : ''}. An admin should look at the runner.`);
}
cost = Math.round(cost * 100) / 100;
const status = v.kind === 'stopped' ? '__STOPPED__' : '__LOST__';
const head = v.kind === 'stopped' ? `Stopped in n8n ${whereOf(row)}.` : `${v.why}, ${whereOf(row)}. ${v.by} closed the run.`;
const summary = [head, ...notes].join(' ').slice(0, 4000);
const ev = (kind, f) => ({ run_id: row.run_id, at: v.now, kind, stage: '', gate: '', outcome: '', actor: '', detail: '', request_id: '', session_id: '',
  cost_usd: 0, execution_id: String(row.execution_id ?? ''), ...f });
const events = [
  ...jobs.map((j) => ev('stage result', { stage: j.stage, request_id: j.request_id, outcome: j.stopped ? 'stopped' : (j.status ?? j.state), cost_usd: Number(j.cost_usd) || 0,
    session_id: j.session_id ?? '', detail: String(j.summary || 'Stopped with the run.').slice(0, 4000) })),
  ev('run finished', { outcome: status, stage: row.stage ?? '', gate: row.pending_gate ?? '', actor: v.kind === 'stopped' ? 'n8n' : v.by, detail: summary }),
];
return [{ json: { go: 'close', run_id: row.run_id, events, row: { status, summary, finished_at: v.now, cost_usd: cost,
  cost_by_stage: [...byStage].map(([k, n]) => `${k} ${n.toFixed(2)}`).join(' · '), agent_minutes: Math.round(minutes * 10) / 10, branch: branch ?? '', commit: commit ?? '',
  pr_url: pr_url ?? '', runner_versions: runner_versions ?? '', build_checks: sumBuildChecks(build_checks_each), build_checks_each: build_checks_each ?? '' },
  closing: JSON.stringify({ state: 'to send', since, kind: v.kind, by: v.by, why: v.why, stopped_at: v.stopped_at, was: row.status, where: whereOf(row), notes, cost_open: open }) } }];
"""

STOP_CLAIM_JS = N8N_SAYS_JS + r"""
// Whoever changes the row's closing text from exactly what it is now sends the email. Everyone else finds it changed.
const row = $input.first().json, c = closingOf(row);
const now = nowOf($('Close a stopped run').first().json.body);
if (!c || !row.finished_at) return [];
return [{ json: { run_id: row.run_id, before: row.closing, after: JSON.stringify({ ...c, state: 'sending', at: now.toISO(), execution: String($execution.id) }) } }];
"""

STOP_NOTICE_JS = N8N_SAYS_JS + r"""
// The closing email and the run report of a run whose execution ended in n8n, from the run's record and its history.
const s = $('Read the settings').first().json;
const row = $('Claim the closing email').first().json, c = closingOf(row);
const client = $('Read the client').first().json;
const log = $('Read the whole history').all().map((i) => i.json).filter((e) => e?.run_id);
const admins = adminsOf(s), to = row.approver || admins[0], lost = c.kind === 'lost';
const costText = `${c.cost_open ? 'at least ' : ''}${usdText(row.cost_usd, row.mode)}${c.cost_open ? '; what the stopped stage still cost is not included' : ''}`;
const entries = log.filter((e) => ['gate decided', 'gate expired'].includes(e.kind)).map((e) => ({ gate: e.gate, at: e.at,
  label: e.kind === 'gate expired' ? 'expired' : e.outcome, by: e.gate === 'gate2' && /^n8n/.test(e.actor ?? '') ? 'automatic checks' : e.actor, comment: e.detail ?? '' }));
const cells = (e, n) => [esc(GATE_NAMES[e.gate] ?? e.gate), esc(cap(e.label)), esc(when(e.at)), esc(e.by), esc(String(e.comment).slice(0, n))];
const stages = [];
for (const e of log.filter((x) => x.kind === 'stage result')) {
  let x = stages.find((y) => y.stage === e.stage);
  if (!x) stages.push(x = { stage: e.stage, attempts: 0, cost: 0 });
  x.attempts += 1; x.cost += Number(e.cost_usd) || 0; x.last = e.outcome;
}
const LAST = { done: 'Done', needs_input: 'Asked questions', failed: 'Failed', stopped: 'Stopped', 'no result': 'No result', refused: 'Not started' };
const stageHead = ['Stage', 'Attempts', 'Last result', 'Cost'];
const stageRows = [...stages.map((x) => [esc(cap(x.stage)), String(x.attempts), esc(LAST[x.last] ?? x.last), `USD ${x.cost.toFixed(2)}`]),
  ['<strong>Total</strong>', String(stages.reduce((n, x) => n + x.attempts, 0)), '', `<strong>${c.cost_open ? 'at least ' : ''}USD ${(Number(row.cost_usd) || 0).toFixed(2)}</strong>`]];
const test = row.mode !== 'live';
const lead = dur(toDT(row.finished_at).diff(toDT(row.started_at), 'seconds').seconds);
const files = String(row.files_changed ?? '').split('\n').filter(Boolean);
const title = lost ? 'The run was closed: n8n lost it' : 'The run was stopped in n8n';
const what = lost ? `${c.why}, ${c.where}. ${c.by} closed the run.` : `The run's execution was stopped in n8n ${c.where}${c.stopped_at ? `, on ${when(c.stopped_at)}` : ''}.`;
const kept = [row.pr_url ? 'pull request' : '', row.branch ? 'branch' : ''].filter(Boolean);
const left = kept.length ? `The ${kept.join(' and the ')} stay${kept.length > 1 ? '' : 's'} on GitHub as ${kept.length > 1 ? 'they are' : 'it is'}. ${row.pr_url ? 'Close the pull request and delete the branch there if the change is not needed any more.' : 'Delete the branch there if the change is not needed any more.'}`
  : 'Nothing of this run is on GitHub.';
const repo = String(row.code_repo ?? '').replace(/\.git$/, '');
const branchLink = row.branch ? (/^https:\/\/github\.com\//.test(repo) ? link(`${repo}/tree/${row.branch}`, row.branch) : esc(row.branch)) : 'none';
const body = callout(esc(what), C.warn, C.warn_soft)
  + (c.notes ?? []).map((n) => `<p style="margin:0 0 10px">${esc(n)}</p>`).join('') + `<p style="margin:0 0 14px">${esc(left)}</p>`
  + factsTable([['Was', esc(c.was)], ['Pull request', row.pr_url ? link(row.pr_url) : 'none'], ['Branch', branchLink], ['Lead time', esc(lead)], ['Agent cost', esc(costText)]])
  + (stages.length ? `<div style="font-weight:600;margin:20px 0 8px">Agent cost by stage</div>` + dataTable(stageHead, stageRows)
    + (test ? `<div style="font-size:12px;color:${C.muted};margin-top:6px">Test run: sample figures, nothing was charged.</div>` : '') : '')
  + (entries.length ? `<div style="font-weight:600;margin:20px 0 8px">Decisions</div>` + dataTable(['Gate', 'Decision', 'When', 'By', 'Comment'], entries.map((e) => cells(e, 500))) : '')
  + (c.report_url ? callout(`<strong>The run report is saved in the client's Google Drive folder.</strong> ${link(c.report_url, 'Open the report')}`, C.accent, C.accent_soft) : '%%REPORT%%')
  + `<div style="font-size:13px;color:${C.muted};margin-top:16px">The run report (what changed, the checks, every decision, time and cost) is attached.</div>`;
const clientName = client?.display_name || row.client;
const report = { html: docHtml({ kicker: 'Run report', title: row.project, rows: [
    ['Run', esc(row.run_id)], ['Client', esc(`${clientName} (${row.client})`)], ['Category', esc(catLabel(row.category))], ...(row.module_asked ? [['Module', esc(row.module || `${row.module_asked}, asked for`)]] : []), ['Outcome', `<b>${lost ? 'Closed by an admin' : 'Stopped in n8n'}</b>`],
    ['Requested by', esc(row.requested_by || 'not given (API)')], ['Decisions by', esc(row.approver)], ['Started', esc(when(row.started_at))], ['Closed', esc(when(row.finished_at))],
    ['Lead time', esc(lead)], ['Agent time', `${Number(row.agent_minutes) || 0} min`], ['Agent cost', esc(costText)],
    ['Pull request', row.pr_url ? `<a href="${esc(row.pr_url)}">${esc(row.pr_url)}</a>` : 'none'], ['Branch', esc(row.branch || 'none')], ['Commit', esc(row.commit || 'none')],
    ['Rounds', `analyse ${row.rounds_analyse ?? 0}, build ${row.rounds_build ?? 0}`], ...recordRows(row), ...(row.oca_dependencies ? [['OCA dependencies', esc(row.oca_dependencies)]] : [])],
  note: test ? 'Test run: the agent was simulated.' : '',
  body: `<h2>Summary</h2><p>${esc(what)}</p>` + (c.notes ?? []).map((n) => `<p>${esc(n)}</p>`).join('') + `<p>${esc(left)}</p>`
    + `<h2>What changed</h2>` + (files.length ? `<ul>${files.map((f) => `<li>${MD_DOC.code(esc(f))}</li>`).join('')}</ul>` : '<p>No code was changed.</p>')
    + (row.gate2 ? `<h3>Gate 2: automated checks</h3>` + String(row.gate2).split(' | ').map((x) => `<p>${esc(x)}</p>`).join('') : '')
    + `<h2>Decisions</h2>` + (entries.length ? docTable(['Gate', 'Decision', 'When', 'By', 'Comment'], entries.map((e) => cells(e, 1500))) : '<p>None.</p>')
    + `<h2>Time and agent cost</h2>` + (stages.length ? docTable(stageHead, stageRows) : '<p>No stage ran.</p>')
    + (test ? '<p style="color:#6b7280;font-size:9pt">Test run: sample results and sample cost figures, nothing was charged.</p>' : '') }) };
return [{ json: { to, copy_to: without(admins, to).join(', '), sender: s.sender_email, subject: `[${row.run_id}] ${title} · ${row.project}`, report, closing: row.closing,
  run: { run_id: row.run_id, execution_id: row.execution_id, project: row.project, client: row.client, client_name: clientName,
    drive_enabled: s.drive_enabled === true && !c.report_url, drive_root_folder_id: String(s.drive_root_folder_id ?? '').trim() },
  html: emailHtml({ preheader: title, kicker: lost ? 'Run closed' : 'Run stopped', title,
    intro: `This run ends here. ${lost ? '' : 'Nobody has to answer an earlier email: '}${lost ? 'Its' : 'its'} decision links no longer work. Start a new run if the change is still needed.`,
    facts: runFacts(row), body, footer: runFooter(row, row.n8n_execution) }) } }];
"""

OVER_JS = N8N_SAYS_JS + r"""
// Every open run against what n8n says. calls: runs to close now (or whose closing email still has to go out); each is
// checked once more, on its own, by "Close a stopped run". lost: runs whose execution is gone; only an admin closes those.
const s = $('Read settings (stops)').first().json;
const access = $('May n8n be asked? (all)').first().json;
const runs = $('Open runs of this layout').all().map((i) => i.json);
let problem = accessProblem(access);
const calls = [], lost = [];
if (!problem) {
  $('Ask n8n about each run').all().forEach((item, i) => {
    const row = runs[i], x = row.finished_at ? { state: 'canceled' } : executionState(item.json);
    if (x.state === 'canceled' || row.closing) calls.push(row.run_id);
    // a run that closes at this very moment is not lost: its record gets a few minutes
    else if (x.state === 'lost' && $now.diff(toDT(row.updated), 'minutes').minutes >= __GRACE__) lost.push({ ...row, why: x.why });
    else if (x.state === 'unknown' && [401, 403].includes(statusOf(item.json))) problem = accessProblem(item.json);
  });
}
return [{ json: { calls, lost: problem ? [] : lost, problem, open: runs.filter((r) => !r.finished_at).length, to: adminsOf(s).join(', '), sender: s.sender_email,
  form: `${String(s.n8n_url ?? '').replace(/\/$/, '')}/form/__FORM__` } }];
"""

LOST_EMAIL_JS = r"""
// Once a day, one email for all of them: the runs only an admin can close, or that n8n cannot be asked at all.
const x = $('What is over').first().json;
const daily = $('Every day').isExecuted || ($('Check stopped runs now').isExecuted && $('Check stopped runs now').first().json.body?.summary === true);
if (!daily || !x.to || (!x.problem && !x.lost.length)) return [];
const n = x.lost.length, one = n === 1;
const mail = x.problem ? { subject: '[Open runs] n8n cannot be asked about the open runs', kicker: 'Open runs', title: 'n8n cannot be asked about the open runs',
    intro: `${esc(x.problem)} So the automation cannot see whether ${x.open === 1 ? 'the open run was' : `one of the ${x.open} open runs was`} stopped in n8n. A stopped run is not closed until this works again. Runs that are not stopped go on as usual.`,
    body: callout('<strong>What to do</strong><br>For a refused key: create a new one in n8n (Settings, n8n API), save it in <code>secrets/n8n_api_key</code> and run <code>n8n/deploy.py</code>. Otherwise check that the public API of n8n is switched on.', C.warn, C.warn_soft), cta: '' }
  : { subject: `[Open runs] ${n} run${one ? '' : 's'} to close by hand`, kicker: 'Open runs', title: `${n} open run${one ? ' has' : 's have'} no execution in n8n any more`,
    intro: `${one ? 'This run is' : 'These runs are'} still open in the record, but n8n deleted ${one ? 'its execution' : 'their executions'} or ${one ? 'it' : 'they'} crashed. ${one ? 'It' : 'They'} cannot go on. ${one ? 'It is' : 'They are'} not closed automatically, because n8n does not confirm that ${one ? 'it was' : 'they were'} stopped.`,
    body: dataTable(['Run', 'Project', 'Submitter', 'Was', 'Reason'], x.lost.map((r) => [link(`${x.form}?run_id=${encodeURIComponent(r.run_id)}`, r.run_id), esc(r.project), esc(r.requested_by), esc(r.status), esc(r.why)]))
      + `<div style="font-size:13px;color:${C.muted};margin-top:8px">Open a run's link, or the form, and send it: n8n is asked once more, then the run is closed. Its submitter gets the closing email with the run report, and the admins get their copy.</div>`,
    cta: button(x.form, 'Close a lost run') };
return [{ json: { to: x.to, sender: x.sender, subject: mail.subject, html: emailHtml({ preheader: mail.title, kicker: mail.kicker, title: mail.title, intro: mail.intro, facts: '', body: mail.body,
  cta: mail.cta, ctaNote: mail.cta ? 'For admins, signed in to n8n.' : '', footer: 'Sent by the code-automation framework (CA – scheduler), at most once a day.' }) } }];
"""


def n8n_get(wf, name, pos, path, **extra):
    """One question to n8n's own API. Any answer goes on: the code after it reads the HTTP status."""
    return wf.add(name, "n8n-nodes-base.httpRequest", 4.2, {
        "method": "GET", "url": f"={SELF}/api/v1{path}", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth",
        "options": {"timeout": 30000, "response": {"response": {"fullResponse": True, "neverError": True}}}}, pos,
        credentials=N8N_API, onError="continueRegularOutput", **extra)


def close_run_call(wf, name, pos, body, **extra):
    """Asks CA – scheduler to check one run with n8n, and to close it when n8n says that it was stopped."""
    return wf.add(name, "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{SELF}/webhook/{CLOSE_RUN_API}", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json", "jsonBody": body,
        "options": {"timeout": 90000, "response": {"response": {"neverError": True}}}}, pos, credentials=CA_ADMIN,
        onError="continueRegularOutput", **extra)


def closing_update(wf, name, pos, run_id, before, values, **extra):
    """Changes a run's row only while its closing text is exactly `before`: one UPDATE, so only one caller can win."""
    return wf.add(name, "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "update", "dataTableId": table("ca_runs"), "matchType": "allConditions",
        "filters": {"conditions": [{"keyName": "run_id", "condition": "eq", "keyValue": run_id},
                                   {"keyName": "closing", "condition": "eq", "keyValue": before}]},
        "columns": mapping("ca_runs", values), "options": {}}, pos, **extra)


def build_stops(wf):
    """Runs stopped in n8n. One place closes them ("Close a stopped run", one run per call), whoever finds them: the check
    every 5 minutes, a gate link, CA – error alert, or an admin's form."""
    Y = 1100
    wf.add("Every 5 minutes", "n8n-nodes-base.scheduleTrigger", 1.2, {
        "rule": {"interval": [{"field": "minutes", "minutesInterval": 5}]}}, (0, Y))
    wf.add("Every day", "n8n-nodes-base.scheduleTrigger", 1.2, {
        "rule": {"interval": [{"field": "days", "daysInterval": 1, "triggerAtHour": 8, "triggerAtMinute": 0}]}}, (0, Y + 200),
        notes="08:00: the same check, and one email to the admins when there are runs only they can close, or when n8n "
              "cannot be asked.")
    webhook(wf, "Check stopped runs now", (0, Y + 400), STOPPED_RUNS_PATH, "POST", "onReceived", auth=CA_API,
            notes="The same check at once (header X-CA-Token). Body {\"summary\": true}: with the daily email.")
    read_settings(wf, "Read settings (stops)", (240, Y + 200))
    wf.add("Read the unfinished runs", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "get", "dataTableId": table("ca_runs"), "matchType": "anyCondition",
        "filters": {"conditions": [{"keyName": "finished_at", "condition": "isEmpty"}, {"keyName": "closing", "condition": "isNotEmpty"}]},
        "returnAll": True}, (480, Y + 200), alwaysOutputData=True,
        notes="Open runs, and closed ones whose closing email is not sent yet.")
    code(wf, "Open runs of this layout", (720, Y + 200), N8N_SAYS_JS + f"""
return $input.all().map((i) => i.json).filter((r) => r?.run_id && String(r.n8n_execution ?? '').includes('/workflow/{CODE_RUN_ID}/'))
  .map((r) => ({{ json: {{ run_id: r.run_id, project: r.project, requested_by: r.requested_by, status: r.status, finished_at: r.finished_at, closing: r.closing,
    updated: r.updatedAt, execution: executionsOf(r).at(-1) ?? '0' }} }}));
""", lib=True)
    n8n_get(wf, "May n8n be asked? (all)", (960, Y + 200), f"/workflows/{CODE_RUN_ID}", executeOnce=True,
            notes="First: does n8n answer, and may the key see the code run? Otherwise nothing is closed.")
    if_true(wf, "n8n answers?", (1200, Y + 200), "={{ $json.statusCode === 200 }}")
    code(wf, "Runs to ask about", (1440, Y + 100), "return $('Open runs of this layout').all().map((i) => ({ json: { execution: i.json.execution } }));")
    n8n_get(wf, "Ask n8n about each run", (1680, Y + 100), "/executions/{{ $json.execution }}")
    code(wf, "What is over", (1920, Y + 200), OVER_JS.replace("__FORM__", CLOSE_RUN_FORM).replace("__GRACE__", "5"), lib=True)
    code(wf, "Runs to close", (2160, Y + 100), "return $json.calls.map((run_id) => ({ json: { run_id } }));", )
    close_run_call(wf, "Close each run", (2400, Y + 100), "={{ JSON.stringify({ run_id: $json.run_id }) }}")
    wf.nodes[-1]["parameters"]["options"]["batching"] = {"batch": {"batchSize": 1, "batchInterval": 200}}
    code(wf, "Runs only an admin can close", (2160, Y + 320), LOST_EMAIL_JS, lib=True)
    email(wf, "Email the open runs", (2400, Y + 320), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}", "={{ $json.sender }}")
    for start in ("Every 5 minutes", "Every day", "Check stopped runs now"):
        wf.link(start, "Read settings (stops)")
    wf.chain("Read settings (stops)", "Read the unfinished runs", "Open runs of this layout", "May n8n be asked? (all)", "n8n answers?")
    wf.link("n8n answers?", "Runs to ask about", 0)
    wf.link("n8n answers?", "What is over", 1)
    wf.chain("Runs to ask about", "Ask n8n about each run", "What is over", "Runs to close", "Close each run")
    wf.chain("What is over", "Runs only an admin can close", "Email the open runs")

    # ---- one run
    Y = 1900
    webhook(wf, "Close a stopped run", (0, Y), CLOSE_RUN_API, "POST", "responseNode", auth=CA_ADMIN,
            notes="POST {run_id}. Header X-CA-Admin-Token. Asks n8n about the run and closes it only when n8n says that its "
                  "execution was stopped. {closed_by: <admin>} also closes a run whose execution is gone or crashed.")
    read_settings(wf, "Read the settings", (240, Y))
    runs_get(wf, "Find the stopped run", (480, Y), "run_id", "={{ String($('Close a stopped run').first().json.body?.run_id ?? '') }}")
    code(wf, "First look", (720, Y), STOP_FIRST_LOOK_JS.replace("__CODE_RUN__", CODE_RUN_ID), lib=True)
    switch(wf, "Then", (960, Y), "={{ $json.go }}", ["ask", "send", "answer"])
    n8n_get(wf, "May n8n be asked?", (1200, Y - 200), f"/workflows/{CODE_RUN_ID}")
    look = "$('First look').first().json"
    n8n_get(wf, "The run's execution", (1440, Y - 200), f"/executions/{{{{ {look}.execution }}}}")
    n8n_get(wf, "The execution at the gate", (1680, Y - 200), f"/executions/{{{{ {look}.waiting }}}}",
            notes="The same one, unless the run was started again with n8n's Retry.")
    for i, (name, query) in enumerate((("Executions at work", "&status=running"), ("Executions waiting", "&status=waiting"),
                                       ("Latest executions", ""))):
        n8n_get(wf, name, (1920 + 240 * i, Y - 200), f"/executions?workflowId={CODE_RUN_ID}&limit=250{query}")
    code(wf, "What n8n says", (2640, Y - 200), STOP_VERDICT_JS, lib=True)
    if_true(wf, "Close it?", (2880, Y - 200), "={{ $json.go === 'close' }}")
    wf.add("Stop it on the runner", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": "=" + RUNNER + "/runs/{{ $json.run_id }}/stop", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json", "jsonBody": "{}",
        "options": {"timeout": 60000, "response": {"response": {"fullResponse": True, "neverError": True}}}}, (3120, Y - 260),
        credentials=CODE_RUNNER, onError="continueRegularOutput",
        notes="Ends the run's stage, waiting or at work, with its Gate 2 check, and refuses later ones. Answers what each stage came to.")
    history_of = lambda name, pos, run: wf.add(name, "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "get", "dataTableId": table("ca_run_events"), "matchType": "allConditions",
        "filters": row_filter("run_id", run), "returnAll": True}, pos, alwaysOutputData=True)
    history_of("Read the history", (3360, Y - 260), "={{ $('What n8n says').first().json.run_id }}")
    code(wf, "How it ended", (3600, Y - 260), STOP_RECORD_JS.replace("__STOPPED__", STATUS_STOPPED).replace("__LOST__", STATUS_LOST), lib=True)
    if_true(wf, "Everything ended?", (3840, Y - 260), "={{ $json.go === 'close' }}")
    e = "$('How it ended').first().json"
    still_open = {"conditions": [{"keyName": "run_id", "condition": "eq", "keyValue": f"={{{{ {e}.run_id }}}}"},
                                 {"keyName": "finished_at", "condition": "isEmpty"}]}
    wf.add("Note the stop", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "update", "dataTableId": table("ca_runs"), "matchType": "allConditions", "filters": still_open,
        "columns": mapping("ca_runs", {"closing": f"={{{{ {e}.closing }}}}"}), "options": {}}, (4080, Y - 120), alwaysOutputData=True)
    code(wf, "Not closed yet", (4320, Y - 120), f"return [{{ json: {{ code: {e}.code, state: {e}.state, message: {e}.message }} }}];")
    wf.add("Close the run", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "update", "dataTableId": table("ca_runs"), "matchType": "allConditions", "filters": still_open,
        "columns": mapping("ca_runs", {**{k: f"={{{{ {e}.row.{k} }}}}" for k in ("status", "summary", "finished_at", "cost_usd", "cost_by_stage",
                                                                               "agent_minutes", "branch", "commit", "pr_url",
                                                                               "runner_versions", "build_checks", "build_checks_each")},
                                       "pending_gate": "", "gate_token": "", "gate_page": "", "resume_url": "", "closing": f"={{{{ {e}.closing }}}}"}),
        "options": {}}, (4080, Y - 340), alwaysOutputData=True,
        notes="One UPDATE that works only while the run is open: of two checks at the same moment, one closes it.")
    if_true(wf, "Closed by this check?", (4320, Y - 340), "={{ !!$json.run_id }}")
    code(wf, "Closing events", (4560, Y - 400), f"return {e}.events.map((x) => ({{ json: x }}));")
    insert_events(wf, "Log the closing", (4800, Y - 400))
    code(wf, "Closed", (5040, Y - 300), "return [{ json: { code: 200, state: 'closed', message: `Run ${$('Find the stopped run').first().json.run_id} is closed.` } }];")
    code(wf, "Closed by another check", (4560, Y - 180), "return [{ json: { code: 200, state: 'closed', message: `Run ${$('Find the stopped run').first().json.run_id} is closed already.` } }];")
    body = "={{ JSON.stringify({ ok: $json.state === 'closed', state: $json.state, message: $json.message }) }}"
    respond(wf, "Answer, then email", (5280, Y - 300), body, "={{ $json.code }}", content_type="application/json")
    respond(wf, "Answer", (4560, Y + 100), body, "={{ $json.code }}", content_type="application/json")
    wf.chain("Close a stopped run", "Read the settings", "Find the stopped run", "First look", "Then")
    wf.link("Then", "May n8n be asked?", 0)
    wf.link("Then", "Closed", 1)
    wf.link("Then", "Answer", 2)
    wf.chain("May n8n be asked?", "The run's execution", "The execution at the gate", "Executions at work", "Executions waiting",
             "Latest executions", "What n8n says", "Close it?")
    wf.link("Close it?", "Stop it on the runner", 0)
    wf.link("Close it?", "Answer", 1)
    wf.chain("Stop it on the runner", "Read the history", "How it ended", "Everything ended?")
    wf.link("Everything ended?", "Close the run", 0)
    wf.link("Everything ended?", "Note the stop", 1)
    wf.chain("Note the stop", "Not closed yet", "Answer")
    wf.chain("Close the run", "Closed by this check?")
    wf.link("Closed by this check?", "Closing events", 0)
    wf.link("Closed by this check?", "Closed by another check", 1)
    wf.link("Closed by another check", "Answer")
    wf.chain("Closing events", "Log the closing", "Closed", "Answer, then email")

    # ---- its closing email, exactly once: whoever claims it sends it
    X, run = 5520, "$('Find the stopped run').first().json.run_id"
    runs_get(wf, "Read the closed run", (X, Y - 300), "run_id", f"={{{{ {run} }}}}")
    code(wf, "To claim", (X + 240, Y - 300), STOP_CLAIM_JS, lib=True)
    closing_update(wf, "Claim the closing email", (X + 480, Y - 300), "={{ $json.run_id }}", "={{ $json.before }}", {"closing": "={{ $json.after }}"},
                   notes="Works for one caller only; for any other the flow ends here.")
    history_of("Read the whole history", (X + 720, Y - 300), f"={{{{ {run} }}}}")
    wf.add("Read the client", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "get", "dataTableId": table("ca_clients"), "matchType": "allConditions",
        "filters": row_filter("client", "={{ $('Claim the closing email').first().json.client }}"), "returnAll": False, "limit": 1},
        (X + 960, Y - 300), alwaysOutputData=True, executeOnce=True)
    code(wf, "Compose the closing email", (X + 1200, Y - 300), STOP_NOTICE_JS, lib=True)
    m = "$('Compose the closing email').first().json"
    swap = lambda js: (js.replace("$('Compose notice').last().json", m).replace("$('New run').first().json", m + ".run")
                       .replace("'Report to Drive: ", "'Closing report: "))
    if_true(wf, "Closing report to Drive?", (X + 1440, Y - 300), "={{ $json.run.drive_enabled && /^[A-Za-z0-9_-]{10,200}$/.test($json.run.drive_root_folder_id) }}")
    code(wf, "Closing report document", (X + 1440, Y + 80), swap(REPORT_DOC_JS))
    drive_chain(wf, "Closing report", X + 1680, Y + 80, "Closing report document", "Closing email with report")
    code(wf, "Closing email with report", (X + 1680, Y - 300), swap(NOTICE_DOC_JS), lib=True)
    email(wf, "Email the closing", (X + 1920, Y - 300), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}", "={{ $json.sender }}",
          attachments=ATTACH_ALL)
    wf.nodes[-1]["onError"] = "continueErrorOutput"
    d = "$('Closing email with report').first().json.drive"
    closing_update(wf, "The email is sent", (X + 2160, Y - 380), f"={{{{ {m}.run.run_id }}}}", f"={{{{ {m}.closing }}}}", {"closing": ""})
    closing_update(wf, "Send it at the next check", (X + 2160, Y - 180), f"={{{{ {m}.run.run_id }}}}", f"={{{{ {m}.closing }}}}", {
        "closing": f"={{{{ JSON.stringify({{ ...JSON.parse({m}.closing), state: 'to send', tried: true, ...({d}.url ? {{ report_url: {d}.url }} : {{}}) }}) }}}}"},
        notes="The mail server refused it three times: the check every 5 minutes tries again until it goes out.")
    code(wf, "Copy of the closing", (X + 2400, Y - 380), f"""
// The admins' copy: same content and attachment, no link.
const n = $('Closing email with report').first();
const to = {m}.copy_to;
return [{{ json: {{ to, subject: copySubject(n.json.subject), html: to ? adminCopy(n.json.html, n.json.to) : '', sender: n.json.sender }}, ...(n.binary ? {{ binary: n.binary }} : {{}}) }}];
""", lib=True)
    if_true(wf, "Admins to copy?", (X + 2640, Y - 380), "={{ !!$json.to }}")
    email(wf, "Email the closing copy", (X + 2880, Y - 440), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}", "={{ $json.sender }}",
          attachments=ATTACH_ALL, onError="continueRegularOutput")
    if_true(wf, "Closing report in Drive?", (X + 3120, Y - 380), f"={{{{ {d}.status !== 'off' }}}}")
    insert(wf, "Log the closing report", (X + 3360, Y - 380), "ca_run_events", {
        "run_id": f"={{{{ {m}.run.run_id }}}}", "at": "={{ $now.toISO() }}",
        "kind": f"={{{{ {d}.status === 'saved' ? 'document saved' : 'document not saved' }}}}", "outcome": "Run report", "actor": "Google Drive",
        "detail": f"={{{{ {d}.status === 'saved' ? {d}.url + ' (Drive revision ' + {d}.revision + ')' : {d}.reason }}}}",
        "execution_id": f"={{{{ {m}.run.execution_id }}}}"})
    if_true(wf, "Closing report saved?", (X + 3600, Y - 380), f"={{{{ {d}.status === 'saved' }}}}")
    runs_update(wf, "Save the closing folder", (X + 3840, Y - 420), {"drive_folder": f"={{{{ {d}.folder_url }}}}"}, run_id=f"={{{{ {m}.run.run_id }}}}")
    wf.chain("Answer, then email", "Read the closed run", "To claim", "Claim the closing email", "Read the whole history", "Read the client",
             "Compose the closing email", "Closing report to Drive?")
    wf.link("Closing report to Drive?", "Closing report document", 0)
    wf.link("Closing report to Drive?", "Closing email with report", 1)
    wf.link("Closing email with report", "Email the closing")
    wf.link("Email the closing", "The email is sent", 0)
    wf.link("Email the closing", "Send it at the next check", 1)
    wf.chain("The email is sent", "Copy of the closing", "Admins to copy?")
    wf.link("Admins to copy?", "Email the closing copy", 0)
    wf.link("Admins to copy?", "Closing report in Drive?", 1)
    wf.link("Email the closing copy", "Closing report in Drive?")
    wf.link("Closing report in Drive?", "Log the closing report", 0)
    wf.chain("Log the closing report", "Closing report saved?")
    wf.link("Closing report saved?", "Save the closing folder", 0)

    # ---- the admins' form, for a run whose execution is gone
    Y = 3000
    wf.add("Close a lost run form", "n8n-nodes-base.formTrigger", 2.6, {
        "authentication": "n8nUserAuth",
        "formTitle": "Close a lost run",
        "formDescription": "For a run that is still open in the record although n8n deleted its execution or it crashed. n8n is asked "
                           "first: a run that still works or waits is never closed here. The submitter gets the closing email with the "
                           "run report. A run stopped in n8n closes by itself within minutes. Admins only.",
        "formFields": {"values": [EMAIL_FIELD,
            {"fieldLabel": "Run number", "fieldName": "run_id", "fieldType": "text", "requiredField": True, "placeholder": "e.g. R-20261224-17205"}]},
        "responseMode": "onReceived",
        "options": {"path": CLOSE_RUN_FORM, "buttonLabel": "Check and close the run", "appendAttribution": False,
                    "includeUserInOutput": True, "customCss": FORM_CSS}}, (0, Y), webhookId=nid("ca-scheduler", "close-form/webhook"),
        notes="Only n8n logins in ca_settings.admin_emails may use it. The email field says who it was.")
    read_settings(wf, "Read settings (close)", (240, Y))
    code(wf, "Who closes what", (480, Y), PEOPLE_JS + r"""
const f = $('Close a lost run form').first().json, s = $input.first().json;
const who = companyEmail(f.email, s), login = String(f.user?.email ?? '').toLowerCase();
const admin = adminsOf(s).some((a) => a.toLowerCase() === login);
const problem = !admin ? `You are signed in as ${login || 'an unknown user'}, which is not in ca_settings.admin_emails. Ask an admin to close the run.` : who.error;
return [{ json: { ok: !problem, title: admin ? 'The run was not closed' : 'Only admins can close a run', message: problem, run_id: String(f.run_id ?? '').trim(), closed_by: who.email } }];
""")
    if_true(wf, "May they close it?", (720, Y), "={{ $json.ok }}")
    close_run_call(wf, "Close the lost run", (960, Y - 60), "={{ JSON.stringify({ run_id: $json.run_id, closed_by: $json.closed_by }) }}")
    done = {"operation": "completion", "respondWith": "text", "options": {"customCss": FORM_CSS, "appendAttribution": False}}
    wf.add("Show what happened", "n8n-nodes-base.form", 2.5, {**done,
        "completionTitle": "={{ $json.ok ? 'The run is closed' : $json.state === 'stopping' ? 'The run closes soon' : 'The run was not closed' }}",
        "completionMessage": "={{ $json.message ? $json.message + ($json.ok ? ' Its submitter gets the closing email.' : '') : 'No answer from n8n: ' + ($json.error?.message ?? 'try again in a few minutes') }}"},
        (1200, Y - 60), webhookId=nid("ca-scheduler", "close-result/webhook"))
    wf.add("Say why not", "n8n-nodes-base.form", 2.5, {**done, "completionTitle": "={{ $json.title }}", "completionMessage": "={{ $json.message }}"},
           (960, Y + 100), webhookId=nid("ca-scheduler", "close-denied/webhook"))
    wf.chain("Close a lost run form", "Read settings (close)", "Who closes what", "May they close it?")
    wf.link("May they close it?", "Close the lost run", 0)
    wf.link("May they close it?", "Say why not", 1)
    wf.link("Close the lost run", "Show what happened")


# ================================================================ CA – scheduler (reminders)

def build_scheduler(target):
    wf = WF("ca-scheduler", WF_SCHEDULER, "CA – scheduler", target)
    wf.add("Every 15 minutes", "n8n-nodes-base.scheduleTrigger", 1.2, {
        "rule": {"interval": [{"field": "minutes", "minutesInterval": 15}]}}, (0, 0))
    webhook(wf, "Run now", (0, 220), REMINDERS_PATH, "POST", "onReceived", auth=CA_API,
            notes="Runs the same check at once. Body {\"as_of\": \"<ISO time>\"} checks as if it were that time "
                  "(used by the automated tests).")
    read_settings(wf, "Read settings", (240, 100))
    wf.add("Read open runs", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "get", "dataTableId": table("ca_runs"), "matchType": "allConditions",
        "filters": {"conditions": [{"keyName": "finished_at", "condition": "isEmpty"}]}, "returnAll": True}, (480, 100), alwaysOutputData=True,
        notes="Runs not finished yet. The next node keeps those waiting at a gate.")
    code(wf, "Reminders due", (720, 100), f"""
// One reminder per open gate once it has waited reminder_hours, then at most one a day, until it expires.
const s = $('Read settings').first().json;
const asOf = $('Run now').isExecuted ? $('Run now').first().json.body?.as_of : null;
const now = asOf ? toDT(asOf) : $now;
if (!now) throw new Error(`as_of is not a date: ${{asOf}}`);
const hours = Number(s.reminder_hours) || 48;
const out = [];
for (const item of $input.all()) {{
  const r = item.json;
  if (!r?.run_id || !r.pending_gate || !r.gate_token || !r.pending_since || r.finished_at) continue;
  if (!String(r.n8n_execution ?? '').includes('/workflow/{CODE_RUN_ID}/')) continue;   // runs of this layout only
  const since = toDT(r.pending_since), expires = toDT(r.gate_expires_at), reminded = toDT(r.reminded_at);
  if (!since) continue;
  if (now.diff(since, 'hours').hours < hours) continue;
  if (expires && now >= expires) continue;
  if (reminded && now.diff(reminded, 'hours').hours < 24) continue;
  const page = JSON.parse(r.gate_page || '{{}}');
  const linkUrl = `${{String(s.n8n_url).replace(/\\/$/, '')}}/webhook/{DECISION_PATH}?run=${{encodeURIComponent(r.run_id)}}&gate=${{r.pending_gate}}&token=${{r.gate_token}}`;
  const waited = Math.floor(now.diff(since, 'hours').hours);
  const execution = (String(r.resume_url ?? '').match(/\\/webhook-waiting\\/(\\d+)/) ?? [])[1] ?? r.execution_id;   // the one that waits
  out.push({{ json: {{ run_id: r.run_id, execution, gate: r.pending_gate, to: page.recipient || r.approver || adminsOf(s)[0], now: now.toISO(),
    subject: `[${{r.run_id}}] Reminder · ${{page.kicker ?? r.pending_gate}}: ${{page.title ?? 'decision needed'}} · ${{r.project}}`,
    html: emailHtml({{ preheader: `Waiting for ${{waited}} hours`, kicker: `Reminder · ${{page.kicker ?? ''}}`, title: page.title ?? 'A decision is waiting',
      intro: `This run has waited for your decision for ${{waited}} hours.` + (expires ? ` The link expires on ${{esc(when(expires.toISO()))}}; after that the run closes.` : ''),
      facts: runFacts(r), body: page.content_html ?? '',
      cta: button(linkUrl, page.button ?? 'Open the decision page'), ctaNote: 'The same link as in the first email. It works once.',
      footer: runFooter(r, r.n8n_execution) }}) }} }});
}}
return out;
""", lib=True)
    n8n_get(wf, "Ask n8n about the gate", (720, -100), "/executions/{{ $json.execution }}")
    code(wf, "Still waiting?", (840, 100), """
// No reminder for a run that does not wait in n8n any more. When n8n gives no answer the reminder goes out as usual.
const said = $input.all().map((i) => i.json);
return $('Reminders due').all().map((i, k) => ({ json: i.json, pairedItem: k }))
  .filter((i, k) => said[k]?.statusCode === 200 ? said[k].body?.status === 'waiting' : said[k]?.statusCode !== 404);
""")
    email(wf, "Email the reminder", (960, 100), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}",
          "={{ $('Read settings').first().json.sender_email }}")
    runs_update(wf, "Note the reminder", (1200, 100), {"reminded_at": "={{ $('Still waiting?').item.json.now }}"},
                run_id="={{ $('Still waiting?').item.json.run_id }}")
    insert(wf, "Log the reminder", (1440, 100), "ca_run_events", {
        "run_id": "={{ $('Still waiting?').item.json.run_id }}", "at": "={{ $('Still waiting?').item.json.now }}",
        "kind": "reminder sent", "gate": "={{ $('Still waiting?').item.json.gate }}", "actor": "n8n",
        "detail": "={{ 'Reminder emailed to ' + $('Still waiting?').item.json.to }}"})
    code(wf, "Copies for the admins", (1680, 100), """
// The admins get a copy of every reminder, without the link.
const admins = adminsOf($('Read settings').first().json);
return $('Still waiting?').all().map((i) => ({ json: { to: without(admins, i.json.to).join(', '), subject: copySubject(i.json.subject), html: adminCopy(i.json.html, i.json.to) } }))
  .filter((i) => i.json.to);
""", lib=True)
    email(wf, "Email the reminder copies", (1920, 100), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}",
          "={{ $('Read settings').first().json.sender_email }}", onError="continueRegularOutput")
    wf.link("Every 15 minutes", "Read settings")
    wf.link("Run now", "Read settings")
    wf.chain("Read settings", "Read open runs", "Reminders due", "Ask n8n about the gate", "Still waiting?", "Email the reminder", "Note the reminder",
             "Log the reminder", "Copies for the admins", "Email the reminder copies")

    # ---- the shared OCA library: every OCA repository of every active client, brought up to date weekly
    wf.add("Every Monday", "n8n-nodes-base.scheduleTrigger", 1.2, {
        "rule": {"interval": [{"field": "weeks", "weeksInterval": 1, "triggerAtDay": [1], "triggerAtHour": 3,
                               "triggerAtMinute": 0}]}}, (0, 520),
        notes="Weekly, Monday 03:00: the OCA library fetches, for each Odoo version in use, the latest commit of "
              "every repository on that version's branch (and Odoo Enterprise for a version with Enterprise clients). The "
              "commits the clients and runs are fixed at never move here.")
    webhook(wf, "Sync OCA now", (0, 740), OCA_SYNC_PATH, "POST", "onReceived", auth=CA_API,
            notes="The same sync at once (header X-CA-Token). Body {\"simulate\": true} answers without GitHub "
                  "(automated tests); it then fixes missing commits only for the clients named in \"fix_clients\".")
    read_settings(wf, "Read settings (OCA)", (240, 620))
    wf.add("Read open runs (OCA)", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "get", "dataTableId": table("ca_runs"), "matchType": "allConditions",
        "filters": {"conditions": [{"keyName": "finished_at", "condition": "isEmpty"}]}, "returnAll": True}, (480, 620), alwaysOutputData=True,
        notes="Their fixed commits stay in the library until they end.")
    read_clients(wf, "Read clients (OCA)", (720, 620))
    wf.nodes[-1]["executeOnce"] = True
    code(wf, "OCA repositories in use", (960, 620), f"const VERSIONS = {json.dumps(ODOO_VERSIONS)};" + OCA_JS + """
// One sync per Odoo version in use (each version has its own library, on its own OCA branch): every OCA repository
// of the active clients on that version (ca_clients.oca_repos), and Odoo Enterprise when the version has Enterprise
// clients. 20.0 always (the default version and the framework's reference list). The runner adds the reference list
// (OCA_REFERENCE_REPOS) and every repository the library already holds (all: true).
// wanted: the same repositories with every commit a client or an open run is fixed at. The library keeps a copy of each and
// removes the copies nobody uses.
const runs = $('Read open runs (OCA)').all().map((i) => i.json).filter((r) => r?.run_id);
const clients = $input.all().map((i) => i.json).filter((r) => r?.client && r.active !== false);
const simulate = $('Sync OCA now').isExecuted && $('Sync OCA now').first().json.body?.simulate === true;
const versions = [...new Set(['20.0', ...clients.map((r) => String(r.version || '20.0'))])].filter((v) => VERSIONS.includes(v)).sort().reverse();
return versions.map((version) => {
  const mine = clients.filter((r) => String(r.version || '20.0') === version);
  const used = mine.flatMap((r) => ocaEntries(r.oca_repos));
  const repos = [...new Set(used.map((e) => e.repo))].sort();
  const open = runs.filter((r) => String(r.version || '20.0') === version).flatMap((r) => ocaEntries(r.oca_repos)).filter((e) => e.commit);
  return { json: { version, repos, wanted: [...new Set([...repos, ...ocaWords([...used, ...open])])].sort(), enterprise: mine.some((r) => r.edition === 'enterprise'), simulate } };
});
""")
    wf.add("Sync the OCA library", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"{RUNNER}/refs/sync", "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify({ repos: $json.wanted, version: $json.version, enterprise: $json.enterprise, all: true, wait: true, prune: true, ...($json.simulate ? { simulate: true } : {}) }) }}",
        "options": {"timeout": 3600000, "response": {"response": {"fullResponse": True, "neverError": True}}}},
        (1200, 620), credentials=CODE_RUNNER, onError="continueRegularOutput",
        notes="One request per Odoo version, each waiting for its sync (a first clone of a big repository takes "
              "minutes). A repository without a branch for that version is reported and does not stop the others.")
    code(wf, "OCA problems", (1440, 620), """
// Email the admins only when something needs them, in one email for every Odoo version synced: a repository that could
// not be synced, a Python package a module needs that the runner image does not have, Odoo Enterprise that could not
// be updated, or a sync that did not run at all.
const s = $('Read settings (OCA)').first().json;
const asks = $('OCA repositories in use').all().map((i) => i.json);
const results = $input.all().map((item, i) => {
  const r = item.json, ask = asks[i] ?? { version: '?', repos: [] };
  const status = Number(r.statusCode) || 0, body = r.body && typeof r.body === 'object' ? r.body : {};
  return { ask, status, body, failed: status !== 200, error: body.error ?? r.error?.message ?? `HTTP ${status}`,
    problems: [...Object.entries(body.problems ?? {}), ...Object.entries(body.pin_problems ?? {}).map(([k, v]) => [k.replace(/@([0-9a-f]{12}).*$/, ' at $1'), v])],
    python: (body.python_packages ?? []).filter((p) => p.installed === false && ask.repos.includes(p.repo)),
    enterprise: ask.enterprise && body.enterprise?.configured && body.enterprise?.problem ? body.enterprise.problem : '' };
});
const needs = results.filter((x) => x.failed || x.problems.length || x.python.length || x.enterprise);
if (!needs.length) return [];
const admins = adminsOf(s);
const allFailed = needs.length === results.length && results.every((x) => x.failed);
const count = needs.reduce((n, x) => n + x.problems.length + (x.enterprise ? 1 : 0), 0);
const section = (x) => `<div style="font-weight:600;font-size:15px;margin:20px 0 8px">Odoo ${esc(x.ask.version)}</div>`
  + (x.failed ? callout(esc(x.error), C.bad, C.bad_soft) : '')
  + (x.problems.length ? dataTable(['Repository', 'Problem'], x.problems.map(([k, v]) => [`OCA/${esc(k)}`, esc(v)])) : '')
  + (x.enterprise ? dataTable(['Repository', 'Problem'], [['Odoo Enterprise', esc(x.enterprise)]]) : '')
  + (x.python.length ? `<div style="font-weight:600;margin:16px 0 8px">Python packages not in the Odoo ${esc(x.ask.version)} images</div>`
    + dataTable(['Repository', 'Package', 'Needed by'], x.python.map((p) => [`OCA/${esc(p.repo)}`, `<code>${esc(p.requirement)}</code>`, esc((p.modules ?? []).join(', '))]))
    + `<div style="font-size:13px;margin-top:6px">Gate 2 refuses a dependency on these modules until the package is added to the runner image (and to production). Nothing is installed automatically.</div>` : '')
  + factsTable([['Repositories in use', esc(x.ask.repos.join(', ') || 'none')],
    ['Synced', esc(Object.entries(x.body.synced ?? {}).map(([k, v]) => `${k} ${String(v.commit ?? '').slice(0, 12)}`).join(', ') || 'none')]]);
const html = emailHtml({ preheader: allFailed ? 'The OCA library could not be synced.' : `${count || 'Some'} OCA librar${count === 1 ? 'y item needs' : 'y items need'} attention.`,
  kicker: 'OCA library', title: allFailed ? 'The OCA library sync did not run' : 'Some OCA repositories need attention',
  intro: allFailed ? 'The weekly sync of the shared OCA library could not run. Runs still use the copies the library already holds; a client whose repository is missing fails at the start of its next stage with the reason.'
    : "The weekly sync of the shared OCA library finished, but some repositories could not be brought up to date. Runs use the copy the library already holds, if any. Each Odoo version has its own copy, on its own OCA branch: a repository without a branch for a version is not ported to that version yet. Remove it from the clients on that version (Change OCA repositories form) or wait for OCA. A client's fixed commit that cannot be fetched stops its runs with the reason, never another commit instead: an admin corrects it with the Update OCA versions form.",
  body: needs.map(section).join('')
    + factsTable([['Checked', asks.some((a) => a.simulate) ? badge('Simulated (automated test)', C.warn, C.warn_soft) : 'Live, against GitHub']]),
  cta: '', ctaNote: '', footer: 'Sent by the code-automation framework (CA – scheduler, weekly OCA library sync).' });
return [{ json: { to: admins.join(', '), subject: `[OCA library] ${allFailed ? 'The sync did not run' : 'Repositories need attention'}`, html, sender: s.sender_email } }];
""", lib=True)
    email(wf, "Email the OCA problems", (1680, 620), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}",
          "={{ $json.sender }}")
    wf.link("Every Monday", "Read settings (OCA)")
    wf.link("Sync OCA now", "Read settings (OCA)")
    wf.chain("Read settings (OCA)", "Read open runs (OCA)", "Read clients (OCA)", "OCA repositories in use", "Sync the OCA library",
             "OCA problems", "Email the OCA problems")
    # clients of before commits were fixed: the weekly sync fixes them once, at the commit it just fetched, and says so
    code(wf, "Commits to fix", (1440, 840), OCA_JS + """
// A client's OCA repository without a commit gets the library's current one: from then on it moves only with Update OCA versions.
// A commit that is there is never touched.
const asked = $('Sync OCA now').isExecuted ? $('Sync OCA now').first().json.body ?? {} : {};
const asks = $('OCA repositories in use').all().map((i) => i.json);
const synced = Object.fromEntries(asks.map((a, i) => [a.version, $input.all()[i]?.json?.body?.synced ?? {}]));
return $('Read clients (OCA)').all().map((i) => i.json)
  .filter((r) => r?.client && r.active !== false && (asked.simulate !== true || (asked.fix_clients ?? []).includes(r.client)))
  .map((r) => {
    const before = ocaEntries(r.oca_repos), have = synced[String(r.version || '20.0')] ?? {};
    const now = before.map((e) => e.commit ? e : { repo: e.repo, commit: have[e.repo]?.commit ?? '' });
    return { json: { client: r.client, display_name: r.display_name || r.client, version: r.version, before: r.oca_repos ?? '', after: ocaWords(now).join(', '), changes: ocaChanges(before, now) } };
  }).filter((i) => i.json.changes.length);
""")
    wf.add("Fix the commits", "n8n-nodes-base.dataTable", 1.1, {
        "resource": "row", "operation": "update", "dataTableId": table("ca_clients"), "matchType": "allConditions",
        "filters": {"conditions": [*row_filter("client", "={{ $json.client }}")["conditions"], *row_filter("oca_repos", "={{ $json.before }}")["conditions"]]},
        "columns": mapping("ca_clients", {"oca_repos": "={{ $json.after }}", "changed_by": "={{ 'weekly OCA library sync' }}",
                                          "changed_at": "={{ $now.toISO() }}"}), "options": {}}, (1680, 840),
        notes="Only when the list is still the one that was read: an admin's change in between wins.")
    code(wf, "Commits fixed", (1920, 840), """
const done = new Set($input.all().map((i) => i.json?.client).filter(Boolean));
const fixed = $('Commits to fix').all().map((i) => i.json).filter((c) => done.has(c.client));
return fixed.flatMap((c) => c.changes.map((x) => ({ json: { client: c.client, at: $now.toISO(), ...x, actor: 'weekly OCA library sync', run_id: '',
  detail: 'It had no commit yet: fixed at the one the library held.' } })));
""")
    insert(wf, "Log the fixed commits", (2160, 940), "ca_client_events",
           {k: f"={{{{ $json.{k} }}}}" for k, _ in TABLES["ca_client_events"]}, onError="continueRegularOutput")
    code(wf, "Fixed commits email", (2160, 780), OCA_JS + OCA_HTML_JS + """
const s = $('Read settings (OCA)').first().json;
const rows = $input.all().map((i) => i.json);
if (!rows.length) return [];
const names = [...new Set(rows.map((r) => r.client))];
const who = Object.fromEntries($('Commits to fix').all().map((i) => [i.json.client, i.json]));
const test = $('Sync OCA now').isExecuted && $('Sync OCA now').first().json.body?.simulate === true;
const html = emailHtml({ preheader: `${names.length} client${names.length === 1 ? '' : 's'}: OCA repositories are now fixed at a commit.`,
  kicker: 'OCA library', title: 'OCA repositories are now fixed at a commit',
  intro: 'These clients had OCA repositories without a commit, so their runs followed the latest version of OCA. Each repository is now fixed at the commit the library holds today, and stays there. If production runs another commit, enter it with the Update OCA versions form.',
  body: names.map((n) => `<div style="font-weight:600;font-size:15px;margin:20px 0 8px">${esc(who[n].display_name)} (${esc(n)}), Odoo ${esc(who[n].version)}</div>`
      + ocaChangesTable(rows.filter((r) => r.client === n))).join('')
    + factsTable([['Checked', test ? badge('Simulated (automated test)', C.warn, C.warn_soft) : 'Live, against GitHub']]),
  cta: '', ctaNote: '', footer: 'Sent by the code-automation framework (CA – scheduler, weekly OCA library sync). The changes are in the ca_client_events data table in n8n.' });
return [{ json: { to: adminsOf(s).join(', '), subject: `[OCA library] Commits fixed for ${names.length === 1 ? who[names[0]].display_name : names.length + ' clients'}`, html, sender: s.sender_email } }];
""", lib=True)
    email(wf, "Email the fixed commits", (2400, 780), "={{ $json.to }}", "={{ $json.subject }}", "={{ $json.html }}", "={{ $json.sender }}")
    wf.chain("Sync the OCA library", "Commits to fix", "Fix the commits", "Commits fixed", "Fixed commits email", "Email the fixed commits")
    wf.link("Commits fixed", "Log the fixed commits")
    build_stops(wf)
    # 5-minute checks would fill n8n's list of executions: only the ones that fail are kept
    return wf.done({"errorWorkflow": WF_ERROR, "saveDataSuccessExecution": "none", "saveDataErrorExecution": "all"})


# ================================================================ CA – all-in-one (single layout)

SECTIONS = [  # (builder, name prefix, title, what it does), top to bottom
    (build_code_run, "", "1 · Code run (Workflow A)",
     "Intake (form or API), the state machine, stages, gates, notices. One execution per run."),
    (build_decision, "Decision · ", "2 · Decision pages",
     "Entry point: a person opens or submits a gate link. Checks the one-time token and wakes the waiting run."),
    (build_github, "GitHub · ", "3 · GitHub events (Workflow B)",
     "Entry point: the GitHub App reports a pull request event of any client repo (signed). Decides Gate 3."),
    (build_clients, "Clients · ", "4 · Clients",
     "Entry points: the Add a client, Change OCA repositories and Update OCA versions forms (admins) and the clients API. Registers a "
     "client or changes its OCA repositories, and refreshes the intake form."),
    (build_scheduler, "Reminders · ", "5 · Reminders, stopped runs and OCA library",
     "Entry points: every 15 minutes (or on demand) reminds people about gates waiting too long; every 5 minutes (or on "
     "demand, or from a gate link) closes runs that were stopped in n8n; a form lets admins close a run n8n lost; every "
     "Monday (or on demand) brings the shared OCA library up to date."),
    (build_error, "Alert · ", "6 · Error alert",
     "Entry point: any execution of this workflow fails. Closes the affected run and emails the team."),
]
SECTION_LEFT = -1700     # every section below the code run starts at this x
SECTION_GAP = 260        # space between the bottom of one section and the title of the next


def extent(wf):
    """(left, top, bottom) of a workflow's canvas, sticky notes included."""
    xs = [n["position"][0] for n in wf.nodes]
    tops = [n["position"][1] for n in wf.nodes]
    bottoms = [n["position"][1] + (n["parameters"].get("height", 100) if "stickyNote" in n["type"] else 100)
               for n in wf.nodes]
    return min(xs), min(tops), max(bottoms)


def build_all_in_one(target):
    """The same six parts on one canvas, stacked top to bottom. Every entry point still starts its own execution."""
    use_layout("single")
    try:
        allwf = WF("ca-all-in-one", WF_ALL_IN_ONE, "CA – all-in-one", target)
        y = 0
        for builder, prefix, title, text in SECTIONS:
            part = builder(target)
            left, top, bottom = extent(part)
            if builder is build_code_run:
                settings = {k: v for k, v in part.settings.items() if k != "errorWorkflow"}
                dx, dy = 0, 0
            else:
                allwf.note(f"Section {title}", (SECTION_LEFT - 60, y), f"## {title}\n{text}", width=900, height=150)
                dx, dy = SECTION_LEFT - left, y + 200 - top
            allwf.absorb(part, prefix, dx, dy)
            y = bottom + dy + SECTION_GAP
        allwf.note("Note: all-in-one", (-2400, -520), (
            "## CA – all-in-one\n"
            "The whole framework on one canvas, for comparison with the six CA workflows. Same design, same "
            "data tables, own web addresses (`ca-all/...`).\n\n"
            "Six sections below, one per entry point. Each entry point still starts its own execution: a run, a "
            "click on a gate link, a GitHub event, a client added, the scheduled checks, a failure.\n\n"
            "The error alert is inside this workflow (n8n runs its Error Trigger when this workflow fails).\n\n"
            "Generated by `n8n/build_workflows.py`: change the script, not this canvas."), width=620, height=330)
        return allwf.done(settings)
    finally:
        use_layout("split")


if __name__ == "__main__":
    for t in ("laptop", "server"):
        for builder in (build_error, build_decision, build_code_run, build_github, build_clients, build_scheduler,
                        build_all_in_one):
            builder(t).dump()
