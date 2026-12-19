"""
Sets up the "Code automation" GitHub App, the one identity the framework uses on GitHub.

    python scripts/github_app_setup.py create                   # once per machine group: creates the app on GitHub
    python scripts/github_app_setup.py create --org my-company  # ...owned by an organisation instead of your account
    python scripts/github_app_setup.py status                   # the app, and the accounts it is installed on
    python scripts/github_app_setup.py webhook --url https://n8n.example.com/webhook/ca/github
    python scripts/github_app_setup.py init                     # only the folder and a webhook secret (tests)

create uses GitHub's "app manifest" flow: this script serves a page on 127.0.0.1, you check the settings and
press the button, GitHub shows you the app it is about to create and you confirm in your own browser, signed in
to your own account. GitHub then hands the new app's details back to this script, which saves them to
secrets/github-app/ (git ignores secrets/):

    app.json          app id, name, owner and links (not secret)
    private-key.pem   the app's private key (secret: it proves "I am this app" to GitHub)
    webhook-secret    GitHub signs every webhook delivery with it (secret)

Nothing secret is printed or sent anywhere but GitHub. The app gets only what runs need: repository contents
(read and write, for the run branch and the memory repo), pull requests (read and write) and metadata (read),
and the pull_request and pull_request_review events. It can reach only the repositories it is installed on.

After create: install the app on the repositories (the success page links there), restart the runner so it reads
the files, then add each client with the Add a client form in n8n. Needs the Python package "cryptography" for
status and webhook (pip install cryptography). Standard library otherwise.
"""
import argparse
import base64
import html
import http.server
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "secrets", "github-app")
API = "https://api.github.com"
PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read"}
EVENTS = ["pull_request", "pull_request_review"]
INK, MUTED, LINE, BG, BRAND, ACCENT, OK, BAD = ("#111827", "#6b7280", "#e5e7eb", "#f3f4f6", "#0f172a", "#1d4ed8",
                                                 "#047857", "#b91c1c")


# ---------------------------------------------------------------- files

def path(name):
    return os.path.join(APP_DIR, name)


def save(name, text, secret):
    """Atomic write; secret files are readable by the owner only (on Linux: chmod 600)."""
    os.makedirs(APP_DIR, exist_ok=True)
    tmp = path(name) + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text if text.endswith("\n") else text + "\n")
    if secret and os.name == "posix":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path(name))


def read(name):
    try:
        with open(path(name), encoding="utf-8-sig") as f:
            return f.read().strip()
    except OSError:
        return ""


def repo_homepage():
    """The app's homepage on GitHub: this framework's repository (from git), or github.com."""
    try:
        url = subprocess.run(["git", "-C", ROOT, "remote", "get-url", "origin"], capture_output=True, text=True,
                             timeout=10).stdout.strip()
    except OSError:
        url = ""
    m = re.search(r"github\.com[/:]([^/]+/[^/]+?)(?:\.git)?$", url)
    return f"https://github.com/{m.group(1)}" if m else "https://github.com"


def env_value(key):
    try:
        with open(os.path.join(ROOT, ".env"), encoding="utf-8") as f:
            for line in f:
                if line.strip().startswith(f"{key}="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


# ---------------------------------------------------------------- GitHub calls as the app

def app_jwt():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    cfg = json.loads(read("app.json") or "{}")
    if not cfg.get("app_id") or not read("private-key.pem"):
        raise SystemExit("No GitHub App on this machine yet: run  python scripts/github_app_setup.py create")
    key = serialization.load_pem_private_key(read("private-key.pem").encode(), password=None)
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    now = int(time.time())
    head = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    body = b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(cfg["app_id"])}).encode())
    return f"{head}.{body}.{b64(key.sign(f'{head}.{body}'.encode(), padding.PKCS1v15(), hashes.SHA256()))}"


def github(method, url_path, auth=None, body=None):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "code-automation-setup"}
    if auth:
        headers["Authorization"] = f"Bearer {auth}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(API + url_path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        with e:
            return e.code, json.loads(e.read() or b"{}")


# ---------------------------------------------------------------- create (manifest flow)

def page(title, body):
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} · Code automation</title><style>
body{{margin:0;background:{BG};font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:{INK}}}
.bar{{background:{BRAND};color:#fff;padding:16px 28px;font-weight:600}}
.card{{max-width:680px;margin:28px auto;background:#fff;border:1px solid {LINE};border-radius:12px;padding:28px}}
h1{{font-size:22px;margin:0 0 6px}} p,li{{line-height:1.55}} .muted{{color:{MUTED};font-size:14px}}
label{{display:block;font-weight:600;margin:18px 0 6px}} input[type=text]{{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid {LINE};border-radius:8px;font-size:15px}}
.check{{display:flex;gap:8px;align-items:flex-start;margin-top:14px}} .check label{{margin:0;font-weight:400}}
button,.button{{display:inline-block;margin-top:24px;background:{ACCENT};color:#fff;border:0;border-radius:8px;padding:12px 20px;font-size:15px;font-weight:600;text-decoration:none;cursor:pointer}}
table{{border-collapse:collapse;width:100%;margin-top:12px}} td{{border-top:1px solid {LINE};padding:8px 6px;font-size:14px;vertical-align:top}} td:first-child{{color:{MUTED};width:38%}}
code{{background:{BG};padding:1px 5px;border-radius:4px;font-family:Consolas,monospace;font-size:13px}}
.ok{{color:{OK};font-weight:600}} .bad{{color:{BAD};font-weight:600}}
</style></head><body><div class="bar">Code automation</div><div class="card">{body}</div></body></html>"""


def create(args):
    if read("app.json") and not args.replace:
        cfg = json.loads(read("app.json"))
        raise SystemExit(f"A GitHub App is already set up here: {cfg.get('slug')} (app id {cfg.get('app_id')}). "
                         "Use --replace to create another one (the old one stays on GitHub until you delete it).")
    state = secrets.token_urlsafe(24)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    n8n = (env_value("N8N_PUBLIC_URL") or "http://localhost:5679").rstrip("/")
    hook = args.webhook_url or f"{n8n}/webhook/ca/github"
    public_hook = hook.startswith("https://") and not any(h in hook for h in ("localhost", "127.0.0.1"))
    owner_url = (f"https://github.com/organizations/{urllib.parse.quote(args.org)}/settings/apps/new" if args.org
                 else "https://github.com/settings/apps/new")
    homepage = args.homepage or repo_homepage()
    result = {}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def send(self, status, text):
            data = text.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            if u.path == "/":
                return self.send(200, start_page())
            if u.path == "/done":
                if q.get("state") != state or not q.get("code"):
                    return self.send(400, page("Not accepted", "<h1>Not accepted</h1><p>This answer did not come from "
                                                              "the page this script opened. Nothing was saved.</p>"))
                try:
                    finish(q["code"])
                except SystemExit as e:
                    result["error"] = str(e)
                    self.send(500, page("Not saved", f"<h1 class='bad'>The app details could not be saved</h1><p>{html.escape(str(e))}</p>"))
                    done.set()
                    return
                self.send(200, success_page())
                done.set()
                return
            self.send(404, page("Not found", "<h1>Not found</h1>"))

        def log_message(self, *a):
            pass

    def start_page():
        manifest = {
            "name": args.name, "url": homepage,
            "description": "Code automation: opens pull requests on the repositories it is installed on and tells "
                           "n8n about their reviews and merges.",
            "redirect_url": f"{base}/done", "public": args.public,
            "default_permissions": PERMISSIONS,
        }
        if public_hook:
            manifest["hook_attributes"] = {"url": hook, "active": True}
            manifest["default_events"] = EVENTS
        rows = "".join(f"<tr><td>{html.escape(k)}</td><td>{v}</td></tr>" for k, v in [
            ("Name", html.escape(args.name) + " <span class='muted'>(must be unique on GitHub)</span>"),
            ("Owner", html.escape(args.org) + " (organisation)" if args.org else "your own GitHub account"),
            ("Who can install it", "any GitHub account you send the link to" if args.public else "only this owner's account"),
            ("Repository permissions", "Contents: read and write · Pull requests: read and write · Metadata: read"),
            ("Webhook", f"<code>{html.escape(hook)}</code> · events: pull request, pull request review" if public_hook
             else f"<span class='bad'>off for now</span>: <code>{html.escape(hook)}</code> cannot be reached from "
                  "GitHub. Set it later with <code>github_app_setup.py webhook --url …</code>"),
        ])
        return page("Create the GitHub App", f"""
<h1>Create the Code automation GitHub App</h1>
<p>GitHub will show you this app before creating it. You confirm there, in your own browser and GitHub account.
The app's key comes back to this computer only, into <code>secrets/github-app/</code>.</p>
<table>{rows}</table>
<form action="{html.escape(owner_url)}?state={html.escape(state)}" method="post">
<input type="hidden" name="manifest" value="{html.escape(json.dumps(manifest))}">
<button type="submit">Continue to GitHub</button></form>
<p class="muted" style="margin-top:18px">Nothing is created until you confirm on GitHub. You can change the app's
settings on GitHub later; the runner checks them before each client is added.</p>""")

    def finish(code):
        status, data = github("POST", f"/app-manifests/{urllib.parse.quote(code)}/conversions")
        if status != 201:
            raise SystemExit(f"GitHub did not hand over the app (HTTP {status}): {data.get('message', '')}")
        cfg = {"app_id": data["id"], "slug": data["slug"], "name": data["name"], "owner": data["owner"]["login"],
               "owner_type": data["owner"].get("type", ""), "html_url": data["html_url"], "client_id": data.get("client_id"),
               "public": args.public, "webhook_url": hook if public_hook else "", "created_at": data.get("created_at")}
        save("private-key.pem", data["pem"], secret=True)
        save("webhook-secret", data.get("webhook_secret") or read("webhook-secret") or secrets.token_urlsafe(32), secret=True)
        save("app.json", json.dumps(cfg, indent=2), secret=False)
        result.update(cfg)                                   # the client secret is not needed and not kept

    def success_page():
        install = f"{result['html_url']}/installations/new"
        return page("GitHub App created", f"""
<h1 class="ok">The GitHub App is created</h1>
<p><strong>{html.escape(result['name'])}</strong> (app id {result['app_id']}), owned by {html.escape(result['owner'])}.
Its key and webhook secret are saved in <code>secrets/github-app/</code>.</p>
<h2 style="font-size:17px;margin-top:22px">Next</h2>
<ol>
<li>Install it on the repositories it should work on: each client's code repo and its memory repo.
<br><a class="button" style="margin-top:10px" href="{html.escape(install)}" target="_blank" rel="noopener">Install the app</a></li>
<li>Restart the runner so it reads the new files (the command is in the terminal window).</li>
<li>In n8n, add each client with the <strong>Add a client</strong> form.</li>
</ol>
<p class="muted">You can close this page.</p>""")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Open {base}/ in your browser (opening it now). Waiting for GitHub; press Ctrl+C to stop.")
    webbrowser.open(f"{base}/")
    try:
        while not done.wait(1):
            pass
    except KeyboardInterrupt:
        raise SystemExit("Stopped; nothing was saved.")
    finally:
        server.shutdown()
    if result.get("error"):
        raise SystemExit(result["error"])
    print(f"Created {result['slug']} (app id {result['app_id']}) owned by {result['owner']}; saved to secrets/github-app/.")
    print("Next: install the app on the repositories, then restart the runner:")
    print("  docker compose -f docker-compose.yml -f docker-compose.local.yml up -d runner   (laptop)")
    if not public_hook:
        print("The webhook is off: GitHub cannot reach " + hook + ". When n8n has a public address (server or tunnel):")
        print("  python scripts/github_app_setup.py webhook --url https://<n8n address>/webhook/ca/github")


# ---------------------------------------------------------------- status, webhook, init

def status(args):
    cfg = json.loads(read("app.json") or "{}")
    code, app = github("GET", "/app", auth=app_jwt())
    if code != 200:
        raise SystemExit(f"GitHub refused the app's key (HTTP {code}): {app.get('message', '')}")
    print(f"App {app['slug']} (id {app['id']}), owner {app['owner']['login']}: {app['html_url']}")
    code, hook = github("GET", "/app/hook/config", auth=app_jwt())
    print(f"Webhook: {hook.get('url') or 'none'} (content type {hook.get('content_type', '-')})" if code == 200
          else "Webhook: none")
    code, installs = github("GET", "/app/installations?per_page=100", auth=app_jwt())
    if code == 200 and installs:
        for i in installs:
            print(f"Installed on {i['account']['login']}: "
                  f"{'all repositories' if i['repository_selection'] == 'all' else 'selected repositories'}")
    else:
        print(f"Not installed anywhere yet: {cfg.get('html_url', app['html_url'])}/installations/new")
    print(f"Files: secrets/github-app/ (private key {'present' if read('private-key.pem') else 'MISSING'}, "
          f"webhook secret {'present' if read('webhook-secret') else 'MISSING'})")


def webhook(args):
    if not args.url.startswith("https://"):
        raise SystemExit("GitHub delivers webhooks to https addresses only.")
    secret = read("webhook-secret") or secrets.token_urlsafe(32)
    save("webhook-secret", secret, secret=True)
    code, data = github("PATCH", "/app/hook/config", auth=app_jwt(),
                        body={"url": args.url, "content_type": "json", "secret": secret, "insecure_ssl": "0"})
    if code != 200:
        raise SystemExit(f"GitHub did not take the webhook (HTTP {code}): {data.get('message', '')}")
    cfg = json.loads(read("app.json") or "{}")
    cfg["webhook_url"] = args.url
    save("app.json", json.dumps(cfg, indent=2), secret=False)
    print(f"Webhook set to {args.url}, signed with secrets/github-app/webhook-secret.")
    print("If the app was created without a webhook: on GitHub, the app's settings, General, tick 'Active' under "
          "Webhook; then Permissions & events: subscribe to 'Pull request' and 'Pull request review'.")


def init(args):
    os.makedirs(APP_DIR, exist_ok=True)
    if not read("webhook-secret"):
        save("webhook-secret", secrets.token_urlsafe(32), secret=True)
        print("Created secrets/github-app/webhook-secret (random; value not shown).")
    print("secrets/github-app/ is ready. The app itself: python scripts/github_app_setup.py create")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create", help="create the GitHub App (opens your browser)")
    c.add_argument("--name", default="Code automation", help="app name; must be unique on GitHub")
    c.add_argument("--org", help="create it under this GitHub organisation instead of your own account")
    c.add_argument("--public", action="store_true", help="let other GitHub accounts (clients) install it")
    c.add_argument("--webhook-url", help="where GitHub sends events (default: N8N_PUBLIC_URL + /webhook/ca/github)")
    c.add_argument("--homepage", help="the app's homepage (default: this framework's repository)")
    c.add_argument("--replace", action="store_true", help="replace the app saved on this machine")
    c.set_defaults(go=create)
    sub.add_parser("status", help="show the app and where it is installed").set_defaults(go=status)
    w = sub.add_parser("webhook", help="set the address GitHub sends events to")
    w.add_argument("--url", required=True)
    w.set_defaults(go=webhook)
    sub.add_parser("init", help="create secrets/github-app/ and a webhook secret only").set_defaults(go=init)
    args = p.parse_args()
    args.go(args)


if __name__ == "__main__":
    main()
