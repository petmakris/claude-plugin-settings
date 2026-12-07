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

Every request must name this server by a name it knows in its Host header:
localhost, 127.0.0.1, ::1, this computer's name, the address it listens on,
and each name given with --allow-host. A web site that points its own name at
this computer (DNS rebinding) is refused, so it can neither read nor save.
"""
import json
import os
import socket
import sys
import traceback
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


STATIC_FOLDERS = ("wa", "fonts")


def static_file(rel, folder="wa"):
    """Bytes and type of a bundled file under static/<folder>, or None. No '..', no hidden parts."""
    parts = [x for x in rel.split("/") if x]
    if not parts or any(x in (".", "..") or x.startswith(".") for x in parts):
        return None
    ext = os.path.splitext(parts[-1])[1]
    if ext not in TYPES:
        return None
    node = resources.files(__package__).joinpath(STATIC, folder, *parts)
    try:
        return node.read_bytes(), TYPES[ext]
    except (OSError, FileNotFoundError):
        return None


def computer_name():
    return socket.gethostname().split(".")[0]


def host_name(value):
    """The name part of a Host header, a host:port or a URL, lowercased, without the port."""
    value = (value or "").strip().lower()
    if "://" in value:
        value = urlparse(value).netloc
    value = value.rsplit("@", 1)[-1]
    if value.startswith("["):
        return value[1:value.find("]")] if "]" in value else ""
    if value.count(":") == 1:
        value = value.split(":")[0]
    return value.rstrip(".")


def known_hosts(listen="127.0.0.1", extra=()):
    """The names this server answers to: this computer's own, the listen address and `extra`."""
    full = socket.gethostname().lower()
    names = {"localhost", "127.0.0.1", "::1", full, full.split(".")[0]}
    if listen not in ("", "0.0.0.0", "::"):
        names.add(host_name(listen))
    names.update(host_name(x) for x in extra)
    names.discard("")
    return frozenset(names)


class Handler(BaseHTTPRequestHandler):
    server_version = "claude-plugin-settings"
    plugin_dirs = ()
    home = None
    allowed_hosts = known_hosts()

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

    def wrong_host(self):
        """Why this request's Host is refused, or "" when it is one of this server's names."""
        asked = self.headers.get("Host")
        if host_name(asked) in self.allowed_hosts:
            return ""
        name = host_name(asked)
        if not name:
            return "Refused: the request names no host. Open the page as http://localhost:PORT/."
        return (f"Refused: this server does not answer as {name}. It answers as "
                f"{', '.join(sorted(self.allowed_hosts))}. If {name} is your own proxy's name, "
                f"start the server with --allow-host {name}.")

    def refuse_wrong_host(self):
        """Send a 403 and say True when the Host is not one of this server's names."""
        why = self.wrong_host()
        if not why:
            return False
        if urlparse(self.path).path.startswith("/api/"):
            self.send_json(403, {"error": why})
        else:
            self.send(403, why + "\n", "text/plain; charset=utf-8")
        return True

    def do_GET(self):
        if self.refuse_wrong_host():
            return
        try:
            self.get()
        except Exception as e:
            # One bad file must not leave the page waiting for an answer that never comes.
            traceback.print_exc(file=sys.stderr)
            self.send_json(500, {"error": f"The server failed ({type(e).__name__}: {e})"})

    def get(self):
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
        elif url.path.split("/")[1] in STATIC_FOLDERS:
            folder = url.path.split("/")[1]
            found = static_file(url.path[len(folder) + 2:], folder)
            if found is None:
                self.send_json(404, {"error": "not found"})
            else:
                self.send(200, found[0], found[1], cache=True)
        else:
            self.send_json(404, {"error": "not found"})

    def refusal(self):
        """Why this POST may not save, or "" when it may.

        A proxy that rewrites Host usually passes the name the browser used
        in X-Forwarded-Host, so that name counts as the page's own too.
        """
        if self.headers.get("X-Settings-Page") != "1":
            return "only the settings page can save"
        origin = self.headers.get("Origin")
        if not origin or origin == "null":
            return ""
        seen = urlparse(origin).netloc
        hosts = [self.headers.get("Host")]
        forwarded = (self.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
        if forwarded:
            hosts.append(forwarded)
        if seen in hosts:
            return ""
        return (f"Not saved: the page was opened as {seen}, but this server was reached as "
                f"{' or '.join(h for h in hosts if h) or 'an unknown host'}. A proxy in front of it "
                f"must pass the Host header on unchanged, or send X-Forwarded-Host.")

    def do_POST(self):
        if self.refuse_wrong_host():
            return
        if urlparse(self.path).path != "/api/set":
            self.send_json(404, {"error": "not found"})
            return
        refusal = self.refusal()
        if refusal:
            self.send_json(403, {"error": refusal})
            return
        try:
            body = self.read_body()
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
        except Exception as e:
            # Whatever went wrong, the page gets an answer it can show.
            traceback.print_exc(file=sys.stderr)
            self.send_json(500, {"error": f"Not saved: the server failed ({type(e).__name__}: {e})"})
            return
        self.send_json(200, {"ok": True, "written": written, "names": account["names"]})

    def read_body(self):
        """The POST body as a dict with the fields /api/set needs, or ValueError."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            raise ValueError("the request has no valid Content-Length")
        if length > 1 << 20:
            raise ValueError("the request is too large")
        body = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(body, dict):
            raise ValueError("the request must be a JSON object")
        if not isinstance(body.get("account") or "", str) or not isinstance(body.get("key"), str):
            raise ValueError("account and key must be text")
        plugins = body.get("plugins") or []
        if not isinstance(plugins, list) or not all(isinstance(x, str) for x in plugins):
            raise ValueError("plugins must be a list of plugin ids")
        return body


def serve(host="127.0.0.1", port=8765, plugin_dirs=(), home=None, allow_hosts=()):
    handler = type("BoundHandler", (Handler,), {
        "plugin_dirs": tuple(os.path.abspath(os.path.expanduser(d)) for d in plugin_dirs),
        "home": home,
        "allowed_hosts": known_hosts(host, allow_hosts),
    })
    try:
        httpd = ThreadingHTTPServer((host, port), handler)
    except OSError as e:
        print(f"claude-plugin-settings: cannot listen on {host}:{port}: {e.strerror or e}", file=sys.stderr)
        return 1
    shown = "localhost" if host in ("127.0.0.1", "::1", "") else host
    print(f"Claude plugin settings: http://{shown}:{httpd.server_address[1]}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
