"""The settings page: a small web server on this computer.

GET  /             the page
GET  /api/state    accounts, plugins and settings (?account=ID)
GET  /api/browse   the folders in one folder, for the path picker (?path=~/x&files=1&hidden=1)
GET  /wa/...       Web Awesome, the component library the page uses, bundled in the package
POST /api/set      {"account", "key", "plugins": [ids], "value"} or {"reset": true}

The page saves only when a person clicks. A POST must carry the header
`X-Settings-Page: 1` and, when the browser sends an Origin, come from the
page's own host; another web site cannot send that header without asking
first, and this server never says yes.
"""
import json
import os
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlparse

from . import core

STATIC = "static"
TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".json": "application/json; charset=utf-8", ".svg": "image/svg+xml",
         ".woff2": "font/woff2", ".map": "application/json; charset=utf-8"}


def static_text(name):
    return resources.files(__package__).joinpath(STATIC, name).read_text(encoding="utf-8")


def page_html():
    html = static_text("page.html")
    return html.replace("/*BACKDROP*/", static_text("backdrop.min.css"))


def static_file(rel):
    """Bytes and type of a bundled file under static/wa, or None. No '..', no hidden parts."""
    parts = [x for x in rel.split("/") if x]
    if not parts or any(x in (".", "..") or x.startswith(".") for x in parts):
        return None
    ext = os.path.splitext(parts[-1])[1]
    if ext not in TYPES:
        return None
    node = resources.files(__package__).joinpath(STATIC, "wa", *parts)
    try:
        return node.read_bytes(), TYPES[ext]
    except (OSError, FileNotFoundError):
        return None


def computer_name():
    return socket.gethostname().split(".")[0]


class Handler(BaseHTTPRequestHandler):
    server_version = "claude-plugin-settings"
    plugin_dirs = ()
    home = None

    def log_message(self, fmt, *args):
        if os.environ.get("CLAUDE_PLUGIN_SETTINGS_LOG"):
            super().log_message(fmt, *args)

    def send(self, code, body, kind="application/json; charset=utf-8", cache=False):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400" if cache else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, code, obj):
        self.send(code, json.dumps(obj))

    def accounts(self):
        return core.find_accounts(self.home)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            self.send(200, page_html(), "text/html; charset=utf-8")
        elif url.path == "/api/state":
            accounts = self.accounts()
            wanted = (parse_qs(url.query).get("account") or [""])[0]
            account = core.account_by_id(accounts, wanted)
            if not accounts:
                self.send_json(200, {"computer": computer_name(), "accounts": [], "state": None})
                return
            if account is None:
                self.send_json(404, {"error": f"no account {wanted}"})
                return
            self.send_json(200, {
                "computer": computer_name(),
                "home": self.home or os.path.expanduser("~"),
                "accounts": [{"id": a["id"], "names": a["names"]} for a in accounts],
                "state": core.state(account, self.plugin_dirs),
            })
        elif url.path == "/api/browse":
            q = parse_qs(url.query)
            one = lambda k: (q.get(k) or [""])[0]
            self.send_json(200, core.browse(one("path"), self.home, files=one("files") == "1",
                                            hidden=one("hidden") == "1"))
        elif url.path.startswith("/wa/"):
            found = static_file(url.path[len("/wa/"):])
            if found is None:
                self.send_json(404, {"error": "not found"})
            else:
                self.send(200, found[0], found[1], cache=True)
        else:
            self.send_json(404, {"error": "not found"})

    def allowed(self):
        if self.headers.get("X-Settings-Page") != "1":
            return False
        origin = self.headers.get("Origin")
        if origin and origin != "null":
            return urlparse(origin).netloc == self.headers.get("Host")
        return True

    def do_POST(self):
        if urlparse(self.path).path != "/api/set":
            self.send_json(404, {"error": "not found"})
            return
        if not self.allowed():
            self.send_json(403, {"error": "only the settings page can save"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(length, 1 << 20)) or b"{}")
            account = core.account_by_id(self.accounts(), body.get("account") or "")
            if account is None:
                raise KeyError("no such account")
            written = core.apply(account, self.plugin_dirs, body.get("key"), body.get("plugins") or [],
                                 body.get("value"), reset=bool(body.get("reset")))
        except KeyError as e:
            self.send_json(404, {"error": str(e).strip("'\"")})
            return
        except ValueError as e:
            self.send_json(400, {"error": str(e)})
            return
        except OSError as e:
            self.send_json(500, {"error": str(e)})
            return
        self.send_json(200, {"ok": True, "written": written, "names": account["names"]})


def serve(host="127.0.0.1", port=8765, plugin_dirs=(), home=None):
    handler = type("BoundHandler", (Handler,), {
        "plugin_dirs": tuple(os.path.abspath(os.path.expanduser(d)) for d in plugin_dirs),
        "home": home,
    })
    httpd = ThreadingHTTPServer((host, port), handler)
    shown = "localhost" if host in ("127.0.0.1", "::1", "") else host
    print(f"Claude plugin settings: http://{shown}:{httpd.server_address[1]}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
