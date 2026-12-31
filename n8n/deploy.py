"""
Deploys the CA workflows to an n8n instance: data tables, settings, clients, credentials, workflows, publishing.

    python n8n/deploy.py                       # laptop (default): n8n at http://localhost:5679, container n8n-local-n8n-1
    python n8n/deploy.py --target server --url https://n8n.example.com --container n8n
    python n8n/deploy.py --check               # only report what would change
    python n8n/deploy.py --layout single       # CA – all-in-one: the same parts on one canvas (for comparison)

Safe to run again at any time (idempotent):
  * Data tables and columns are created when missing, never dropped or retyped. Existing rows stay.
  * Settings: a missing value gets its default; a value someone set is never overwritten.
  * Clients: the register is the ca_clients table (CA – clients adds to it). Once, when it is empty, the clients
    in config/clients.json are copied in (without their GitHub tokens, which the GitHub App replaces). The intake
    form's client list is written from the table at every deploy.
  * Credentials are created only when missing, with fixed IDs (the workflows refer to them by ID). Their
    values come from secrets/ files and are never printed.
  * Workflows are imported with fixed IDs and published. CA – code run is not replaced while a run is
    waiting in it (a waiting run would resume into the new version); --force overrides that.

Needs: an n8n API key in secrets/n8n_api_key (n8n: Settings > n8n API > Create an API key), and docker
access to the n8n container (for the n8n CLI). The key of a Member is enough when that user can edit the CA workflows:
what the API allows only owners and admins (listing credentials), the CLI does. Standard library only.
"""
import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import build_workflows as B  # noqa: E402

SECRETS = os.path.join(ROOT, "secrets")
# Publishing order: the error workflow first (the others name it), the code run before the workflows that wake it.
ORDER = [("ca-error-alert", B.WF_ERROR), ("ca-code-run", B.WF_CODE_RUN), ("ca-decision", B.WF_DECISION),
         ("ca-github-events", B.WF_GITHUB), ("ca-clients", B.WF_CLIENTS), ("ca-scheduler", B.WF_SCHEDULER)]
RETIRED = ["caSetup000000001"]  # replaced by this script
SINGLE = [("ca-all-in-one", B.WF_ALL_IN_ONE)]  # --layout single: one workflow, its own Error Trigger inside
SETTING_DEFAULTS = {"max_rounds": 3, "gate_expiry_hours": 336, "reminder_hours": 48, "gate4_enabled": True,
                    "drive_enabled": False, "max_run_cost_usd": 350}


class Api:
    def __init__(self, url, key):
        self.base = url.rstrip("/") + "/api/v1"
        self.key = key

    def call(self, method, path, body=None, query=None, ok=(200, 201, 204)):
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "X-N8N-API-KEY": self.key, "Accept": "application/json", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code in ok:
                return None
            raise SystemExit(f"n8n API {method} {path} failed: HTTP {e.code} {e.read()[:500].decode(errors='replace')}")

    def all(self, path, query=None):
        out, cursor = [], None
        while True:
            q = dict(query or {}, limit=250)
            if cursor:
                q["cursor"] = cursor
            page = self.call("GET", path, query=q)
            items = page.get("data", page) if isinstance(page, dict) else page
            out += items
            cursor = page.get("nextCursor") if isinstance(page, dict) else None
            if not cursor:
                return out


def read_secret(name, create=False):
    path = os.path.join(SECRETS, name)
    if not os.path.exists(path):
        if not create:
            return None
        os.makedirs(SECRETS, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(secrets.token_urlsafe(32) + "\n")
        print(f"  created secrets/{name} (random; value not shown)")
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


def docker(container, args, stdin=None):
    r = subprocess.run(["docker", "exec", "-i", container, *args], input=stdin, capture_output=True)
    if r.returncode:
        raise SystemExit(f"docker exec {' '.join(args[:2])} failed: {r.stderr.decode(errors='replace')[-800:]}")
    return r.stdout.decode(errors="replace")


def put_file(container, path, content):
    docker(container, ["sh", "-c", f"umask 077 && mkdir -p {os.path.dirname(path)} && cat > {path}"],
           stdin=content.encode("utf-8"))


# The n8n API lists credentials only for the key of an owner or admin (scope credential:list), so the n8n CLI does it.
# Its export holds the encrypted values: it stays in the container, only IDs and names come out, and it is deleted.
LIST_CREDENTIALS = r"""
umask 077; d=$(mktemp -d) || exit 1; trap 'rm -rf "$d"' EXIT
n8n export:credentials --all --output="$d/c.json" >"$d/log" 2>&1; r=$?
if [ $r -ne 0 ]; then grep -q "No credentials found" "$d/log" && { echo "[]"; exit 0; }; tail -c 800 "$d/log" >&2; exit $r; fi
node -e 'const c = JSON.parse(require("fs").readFileSync(process.argv[1], "utf8")); console.log(JSON.stringify(c.map(({ id, name }) => ({ id, name }))))' "$d/c.json"
"""


def list_credentials(container):
    """{id: name} of every credential in this n8n."""
    return {c["id"]: c["name"] for c in json.loads(docker(container, ["sh", "-c", LIST_CREDENTIALS]))}


# ---------------------------------------------------------------- steps

def tables(api, check):
    print("Data tables")
    existing = {t["name"]: t for t in api.all("/data-tables")}
    ids = {}
    for name, cols in B.TABLES.items():
        t = existing.get(name)
        if not t:
            print(f"  {name}: create with {len(cols)} columns")
            if not check:
                t = api.call("POST", "/data-tables", {"name": name, "columns": [{"name": c, "type": ty} for c, ty in cols]})
        else:
            have = {c["name"]: c["type"] for c in api.call("GET", f"/data-tables/{t['id']}/columns")}
            missing = [(c, ty) for c, ty in cols if c not in have]
            wrong = [f"{c} is {have[c]}, expected {ty}" for c, ty in cols if c in have and have[c] != ty]
            for w in wrong:
                print(f"  {name}: WARNING column {w} (left as it is)")
            print(f"  {name}: " + (f"add {', '.join(c for c, _ in missing)}" if missing else "up to date"))
            if not check:
                for c, ty in missing:
                    api.call("POST", f"/data-tables/{t['id']}/columns", {"name": c, "type": ty})
        ids[name] = t["id"] if t else None
    return ids


def settings(api, ids, check, n8n_url):
    print("Settings (ca_settings)")
    tid = ids.get("ca_settings")
    if not tid:
        print("  created with the table: defaults are set on the next run")
        return
    rows = api.call("GET", f"/data-tables/{tid}/rows", query={"limit": 10}).get("data", [])
    if not rows:
        row = {"sender_email": "code-automation@code-automation.test", "n8n_url": n8n_url,
               "admin_emails": "admin@code-automation.test", "email_domains": "code-automation.test", **SETTING_DEFAULTS}
        print(f"  add the settings row (admin {row['admin_emails']}, company domain {row['email_domains']}; edit both for real use)")
        if not check:
            api.call("POST", f"/data-tables/{tid}/rows", {"data": [row], "returnType": "count"})
        return
    if len(rows) > 1:
        print(f"  WARNING {len(rows)} settings rows; the workflows use the first one")
    row = rows[0]
    admins = row.get("admin_emails") or row.get("approver_email") or ""
    domains = sorted({a.split("@")[1].lower() for a in re.split(r"[;,\s]+", admins) if "@" in a})
    fill = {k: v for k, v in {**SETTING_DEFAULTS, "admin_emails": admins, "email_domains": ", ".join(domains)}.items()
            if row.get(k) in (None, "") and v not in (None, "")}
    print("  " + (f"fill {', '.join(f'{k}={v}' for k, v in fill.items())}" if fill else "complete"))
    if fill and not check:
        api.call("PATCH", f"/data-tables/{tid}/rows/update", {
            "filter": {"type": "and", "filters": [{"columnName": "id", "condition": "eq", "value": row["id"]}]},
            "data": fill})


def table_rows(api, tid):
    out, cursor = [], None
    while True:
        page = api.call("GET", f"/data-tables/{tid}/rows", query={"limit": 250, **({"cursor": cursor} if cursor else {})})
        out += page.get("data", [])
        cursor = page.get("nextCursor")
        if not cursor:
            return out


def clients(api, ids, check):
    """The client register. Returns its rows (the intake form lists the active ones)."""
    print("Clients (ca_clients)")
    tid = ids.get("ca_clients")
    if not tid:
        print("  created with the table: the clients in config/clients.json are copied on the next run")
        return []
    rows = table_rows(api, tid)
    if rows:
        print(f"  {sum(1 for r in rows if r.get('active') is not False)} active of {len(rows)}: "
              + ", ".join(r["client"] for r in rows))
        return rows
    path = os.path.join(ROOT, "config", "clients.json")
    if not os.path.exists(path):
        print("  none yet: add the first client with the Add a client form (n8n/README.md)")
        return []
    with open(path, encoding="utf-8-sig") as f:
        old = json.load(f)
    new = [{"client": key, "display_name": key.replace("-", " ").title(), "code_repo": c.get("code_repo", ""), "memory_repo": c.get("memory_repo", ""),
            "default_branch": c.get("default_branch") or "main", "system": c.get("system") or "odoo",
            "version": c.get("version") or "20.0", "edition": c.get("edition") or "community", "active": True,
            "added_by": "deploy.py (from config/clients.json)", "changed_by": "deploy.py (from config/clients.json)"}
           for key, c in old.items()]
    print(f"  copy {', '.join(r['client'] for r in new)} from config/clients.json (repositories only; no token). "
          "The GitHub App replaces the tokens: revoke them in GitHub once the app is installed.")
    if not check and new:
        api.call("POST", f"/data-tables/{tid}/rows", {"data": new, "returnType": "count"})
    return new


def credentials(container, target, check):
    print("Credentials")
    have = list_credentials(container)
    # (credential, secrets/ file with its value, create that file with a random value if missing)
    wanted = [(B.CODE_RUNNER, None, False), (B.GATE_MAIL, None, False), (B.GATE_DECISION, None, False),
              (B.CA_API, "ca_api_token", True), (B.CA_ADMIN, "ca_admin_token", True), (B.N8N_API, "n8n_api_key", False)]
    wanted = [(B.for_target(cred, target), file, create) for cred, file, create in wanted]
    todo = []
    # OAuth credentials cannot be filled from a file: a person enters the client ID and secret and signs in, in n8n.
    # They are created empty (with their fixed IDs) so the workflows that use them can be published.
    oauth = []
    for cred in (B.for_target(B.GOOGLE_DRIVE, target),):
        (ctype, c), = cred.items()
        if c["id"] in have:
            print(f"  {c['name']}: present")
        else:
            print(f"  {c['name']}: create empty (id {c['id']}); then in n8n: Credentials > {c['name']}: "
                  "client ID, client secret, Sign in with Google (n8n/README.md, 'Google Drive')")
            oauth.append({"id": c["id"], "name": c["name"], "type": ctype, "data": {"clientId": "", "clientSecret": ""}})
    for cred, secret_file, create in wanted:
        (ctype, c), = cred.items()
        if c["id"] in have:
            print(f"  {c['name']}: present")
            continue
        if not secret_file:
            raise SystemExit(f"  {c['name']} (id {c['id']}) is missing: create it as described in n8n/README.md")
        print(f"  {c['name']}: create (id {c['id']}, header {B.HEADERS[c['name']]}, value from secrets/{secret_file})")
        todo.append((ctype, c, secret_file, create))
    if check or not (todo or oauth):
        return
    payload = list(oauth)
    for ctype, c, secret_file, create in todo:
        value = read_secret(secret_file, create=create)
        if not value:
            raise SystemExit(f"  secrets/{secret_file} is missing")
        payload.append({"id": c["id"], "name": c["name"], "type": ctype,
                        "data": {"name": B.HEADERS[c["name"]], "value": value}})
    put_file(container, "/tmp/ca-deploy/credentials.json", json.dumps(payload))
    try:
        docker(container, ["n8n", "import:credentials", "--input=/tmp/ca-deploy/credentials.json"])
    finally:
        docker(container, ["rm", "-rf", "/tmp/ca-deploy"])


def check_syntax(container, workflows):
    """Every expression and Code node must parse (n8n/check_expressions.js, run with the n8n container's Node.js):
    a broken one would only fail when its path first runs, in the middle of a run."""
    with open(os.path.join(HERE, "check_expressions.js"), encoding="utf-8") as f:
        script = f.read()
    r = subprocess.run(["docker", "exec", "-i", container, "node", "-e", script],
                       input=json.dumps(workflows).encode("utf-8"), capture_output=True)
    out = r.stdout.decode(errors="replace").strip()
    if r.returncode:
        raise SystemExit(f"  syntax check failed, nothing was deployed:\n    " + out.replace("\n", "\n    ")
                         + (f"\n    {r.stderr.decode(errors='replace')[-400:]}" if r.stderr else ""))
    print(f"  syntax: {out.splitlines()[-1] if out else 'checked'}")


def workflows(api, container, target, check, force, layout, client_rows):
    print("Workflows")
    order, runner_wf = (ORDER, B.WF_CODE_RUN) if layout == "split" else (SINGLE, B.WF_ALL_IN_ONE)
    known = {w["id"]: w for w in api.all("/workflows")}
    waiting = api.all("/executions", {"workflowId": runner_wf, "status": "waiting"}) if runner_wf in known else []
    if waiting and not force:
        raise SystemExit(f"  {known[runner_wf]['name']} has {len(waiting)} waiting run(s) (executions "
                         f"{', '.join(str(e['id']) for e in waiting)}). Finish or stop them first, or use --force.")
    folder = os.path.join(HERE, "workflows", target)
    loaded = {}
    for key, wid in order:
        with open(os.path.join(folder, f"{key}.json"), encoding="utf-8") as f:
            loaded[key] = json.load(f)
    check_syntax(container, list(loaded.values()))
    for key, wid in order:
        print(f"  {key}: {'replace' if wid in known else 'create'} and publish")
    for wid in RETIRED if layout == "split" else []:
        if wid in known and not known[wid].get("isArchived"):
            print(f"  {known[wid]['name']}: archive (replaced by deploy.py)")
    if check:
        return
    for key, wid in order:
        data = loaded[key]
        if B.set_client_options(data, client_rows):
            print(f"  {key}: intake form lists {sum(1 for r in client_rows if r.get('active') is not False)} client(s)")
        content = json.dumps(data, ensure_ascii=False)
        if wid in known and known[wid].get("active"):
            api.call("POST", f"/workflows/{wid}/unpublish", ok=(200, 400))
        put_file(container, f"/tmp/ca-deploy/{key}.json", content)
        docker(container, ["n8n", "import:workflow", f"--input=/tmp/ca-deploy/{key}.json"])
    docker(container, ["rm", "-rf", "/tmp/ca-deploy"])
    for key, wid in order:
        api.call("POST", f"/workflows/{wid}/publish")
        print(f"  {key}: published")
    for wid in RETIRED if layout == "split" else []:
        if wid in known and not known[wid].get("isArchived"):
            if known[wid].get("active"):
                api.call("POST", f"/workflows/{wid}/unpublish", ok=(200, 400))
            api.call("POST", f"/workflows/{wid}/archive")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--target", choices=["laptop", "server"], default="laptop")
    p.add_argument("--url", default="http://localhost:5679", help="n8n address for the API (and the default n8n_url setting)")
    p.add_argument("--container", default="n8n-local-n8n-1")
    p.add_argument("--layout", choices=["split", "single"], default="split",
                   help="split: the five CA workflows (default); single: CA – all-in-one")
    p.add_argument("--check", action="store_true", help="report only, change nothing")
    p.add_argument("--force", action="store_true", help="replace CA – code run even while runs wait in it")
    a = p.parse_args()
    key = read_secret("n8n_api_key")
    if not key:
        raise SystemExit("secrets/n8n_api_key is missing. In n8n: Settings > n8n API > Create an API key, "
                         "then save the key in that file (one line).")
    api = Api(a.url, key)
    print(f"Deploying the {a.target} build ({a.layout} layout) to {a.url}" + (" (check only)" if a.check else ""))
    ids = tables(api, a.check)
    if not a.check:
        ids = {t["name"]: t["id"] for t in api.all("/data-tables") if t["name"] in B.TABLES}
    settings(api, ids, a.check, a.url)
    client_rows = clients(api, ids, a.check)
    credentials(a.container, a.target, a.check)
    workflows(api, a.container, a.target, a.check, a.force, a.layout, client_rows)
    print("Done." if not a.check else "Check finished; nothing was changed.")


if __name__ == "__main__":
    main()
