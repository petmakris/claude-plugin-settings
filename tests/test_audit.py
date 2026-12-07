"""Guard tests for the findings of the audit (A-n ids in its audit.md)."""
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from http.server import ThreadingHTTPServer
from unittest import mock

from claude_plugin_settings import cli, core, server

try:
    from test_core import Fixture, read, write
except ImportError:  # run as the tests package
    from tests.test_core import Fixture, read, write


def strict_json(path):
    """The JSON in path, refusing NaN and Infinity as Claude Code's parser does."""
    def refuse(name):
        raise ValueError(f"{name} is not JSON")
    with open(path, encoding="utf-8") as f:
        return json.loads(f.read(), parse_constant=refuse)


class NumberTest(Fixture):
    # A-1: nan, inf and 1e999 are not numbers; saving one made settings.json invalid
    def test_a1_number_refuses_nan_and_infinity(self):
        for bad in ("nan", "inf", "-inf", "1e999", float("nan")):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.apply("width", ["looks@inline"], bad)
        self.apply("width", ["looks@inline"], "120")
        self.assertEqual(strict_json(self.main["settings"])["pluginConfigs"]["looks@inline"]["options"],
                         {"width": 120})


class DeclarationTest(Fixture):
    # A-4: options that are not a list are a fault of the plugin, never a control
    def test_a4_options_not_a_list_is_a_problem_and_not_saved(self):
        odd = f"{self.home}/plugins/odd"
        write(f"{odd}/.claude-plugin/plugin.json", {"name": "odd", "userConfig": {
            "k": {"type": "string", "title": "K", "options": "abc", "default": "a"}}})
        rows = [r for r in core.state(self.main, [odd], self.storage)["rows"] if r["plugin"] == "odd@inline"]
        self.assertIsNone(rows[0]["options"])
        self.assertIn("not a list", rows[0]["problem"])
        with self.assertRaises(ValueError):
            core.apply(self.main, [odd], "k", ["odd@inline"], "a", storage_factory=self.storage)
        self.assertIsNone(read(self.main["settings"])["pluginConfigs"])


class RaceTest(Fixture):
    # A-5: two saves at the same moment both land
    def test_a5_two_saves_at_once_keep_both(self):
        saves = {"grain": "strong", "loud": True, "width": 120, "backdrop": "frost"}
        lost = 0
        for _ in range(50):
            write(self.main["settings"], {"model": "x"})
            gate = threading.Barrier(len(saves))

            def go(key, value):
                gate.wait()
                self.apply(key, ["looks@inline"], value)
            threads = [threading.Thread(target=go, args=kv) for kv in saves.items()]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            opts = read(self.main["settings"])["pluginConfigs"]["looks@inline"]["options"]
            lost += len(opts) < len(saves)
        self.assertEqual(lost, 0, f"a save lost in {lost} of 50 trials")

    # A-5: a secret save takes Claude Code's own lock on its secure storage
    def test_a5_secret_waits_for_claude_codes_storage_lock(self):
        folder = f"{self.home}/.claude"
        write(f"{folder}/.credentials.json", {"claudeAiOauth": {"t": 1}})
        lock = f"{folder}/.storage-write.lock"
        os.mkdir(lock)  # Claude Code is writing right now
        st = self.storage(folder)
        st.lock_wait = 0.3
        with self.assertRaises(OSError):
            st.set("looks@inline", "token", "s3cret")
        self.assertNotIn("pluginSecrets", read(f"{folder}/.credentials.json"))
        old = time.time() - 60  # a lock left behind by a Claude Code that died
        os.utime(lock, (old, old))
        st.set("looks@inline", "token", "s3cret")
        self.assertEqual(read(f"{folder}/.credentials.json")["pluginSecrets"]["looks@inline"]["token"], "s3cret")
        self.assertFalse(os.path.exists(lock))


class ShapeTest(Fixture):
    # A-11: a settings.json of an unexpected shape is refused with a reason, never a crash
    def test_a11_settings_of_an_odd_shape_is_refused_not_crashed(self):
        for odd, where in (({"pluginConfigs": ["x"]}, "pluginConfigs"),
                           ({"pluginConfigs": {"looks@inline": {"options": "str"}}}, "pluginConfigs.looks@inline.options")):
            write(self.main["settings"], odd)
            with self.assertRaises(ValueError) as e:
                self.apply("grain", ["looks@inline"], "strong")
            self.assertIn(where, str(e.exception))
            self.assertEqual(read(self.main["settings"]), odd)
            s = self.state()
            self.assertIn(where, s["settings_problem"])
            self.assertTrue(s["rows"])


class ServerFixture(Fixture):
    def setUp(self):
        super().setUp()
        handler = type("H", (server.Handler,), {"plugin_dirs": (self.looks,), "home": self.home})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.port = self.httpd.server_address[1]

    def raw_post(self, body, headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        c.putrequest("POST", "/api/set")
        for k, v in headers.items():
            c.putheader(k, v)
        c.endheaders()
        if body:
            c.send(body)
        r = c.getresponse()
        return r.status, json.loads(r.read() or b"{}")


class ServerShapeTest(ServerFixture):
    # A-11: a body that is not an object gets an answer the page can show
    def test_a11_body_of_an_odd_shape_gets_an_answer(self):
        for body in (b"[1]", b'"x"', b'{"account": "default+work", "key": ["k"], "plugins": ["looks@inline"]}',
                     b'{"account": "default+work", "key": "grain", "plugins": "looks@inline", "value": "soft"}'):
            code, out = self.raw_post(body, {"X-Settings-Page": "1", "Content-Length": str(len(body))})
            self.assertEqual(code, 400, body)
            self.assertTrue(out.get("error"), body)

    # A-13: a negative Content-Length is refused at once, never read until the client gives up
    def test_a13_negative_content_length_is_refused(self):
        try:
            code, out = self.raw_post(b"", {"X-Settings-Page": "1", "Content-Length": "-1"})
        except socket.timeout:
            self.fail("the server held the request until the client gave up")
        self.assertEqual(code, 400)


class CliTest(unittest.TestCase):
    # A-15: a bad CLAUDE_PLUGIN_SETTINGS_PORT is a one-line usage error, not a traceback
    def test_a15_bad_port_variable_is_a_usage_error(self):
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_SETTINGS_PORT": "abc"}), redirect_stderr(err):
            with self.assertRaises(SystemExit) as e:
                cli.main([])
        self.assertEqual(e.exception.code, 2)
        self.assertIn("CLAUDE_PLUGIN_SETTINGS_PORT", err.getvalue())

    # A-15: a port in use ends in one line and exit 1
    def test_a15_port_in_use_is_one_line(self):
        taken = socket.socket()
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        self.addCleanup(taken.close)
        err = io.StringIO()
        with redirect_stderr(err):
            code = server.serve("127.0.0.1", taken.getsockname()[1], [])
        self.assertEqual(code, 1)
        self.assertIn("cannot listen", err.getvalue())


# The page's own script, run in node with a stand-in for the few DOM calls it makes.
HARNESS = r"""
const fs=require('fs');
const html=fs.readFileSync(process.argv[2],'utf8');
const script=html.split('<script>')[1].split('</script>')[0];
const els={};
function mk(name){return {_html:[],innerHTML:'',textContent:'',value:'',hidden:false,open:false,checked:false,
  dataset:{},style:{},addEventListener(){},querySelector(s){return el(name+' '+s)},querySelectorAll(){return []},
  insertAdjacentHTML(p,h){this._html.push(h)},append(){},remove(){},setAttribute(){},focus(){}}}
function el(sel){if(!els[sel])els[sel]=mk(sel);return els[sel]}
global.document={querySelector:el,createElement:()=>mk('new'),body:mk('body')};
global.location={hash:''};global.history={replaceState(){}};global.addEventListener=()=>{};
global.fetch=()=>new Promise(()=>{});global.CSS={escape:s=>s};
eval(script+'\n;'+process.env.PAGE_TEST);
"""


def plugin(pid, name, keys):
    return {"id": pid, "name": name, "root": "/p/" + name, "enabled": True, "owner": "", "version": "1",
            "description": "", "keys": keys, "problem": ""}


def row(pid, key, **kw):
    r = {"id": pid + ":" + key, "key": key, "plugin": pid, "title": key, "description": "", "type": "string",
         "options": None, "multiple": False, "min": None, "max": None, "sensitive": False, "required": False,
         "default": "a", "users": [], "variables": [], "value": "a", "saved": False, "changed": False, "problem": ""}
    r.update(kw)
    return r


@unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
class PageTest(unittest.TestCase):
    def run_page(self, data, code):
        page = os.path.join(os.path.dirname(core.__file__), "static", "page.html")
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(HARNESS)
        self.addCleanup(os.unlink, f.name)
        env = dict(os.environ, PAGE_TEST="DATA=" + json.dumps(data) + ";" + code)
        out = subprocess.run(["node", f.name, page], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def data(self, plugins, rows, pages):
        return {"computer": "c", "home": "/h", "accounts": [{"id": "a", "names": ["a"]}], "state": {
            "account": {"id": "a", "names": ["a"], "folders": ["/h/.claude"], "settings": "/h/.claude/settings.json"},
            "settings_problem": "", "secrets": "/h/.claude/.credentials.json", "loose": [],
            "plugins": plugins, "rows": rows, "pages": pages}}

    # A-18: the plugin button and the side menu count the same changed settings
    def test_a18_button_and_side_menu_count_alike(self):
        pid = "every@inline"
        data = self.data([plugin(pid, "every", ["mode", "token"])],
                         [row(pid, "mode", value="c", saved=True, changed=True),
                          row(pid, "token", sensitive=True, stored=True, changed=True)],
                         [{"id": pid + "/alpha", "plugin": pid, "title": "alpha", "keys": ["mode"]},
                          {"id": pid + "/", "plugin": pid, "title": "Other settings", "keys": ["token"]}])
        out = self.run_page(data, f"PLUG={json.dumps(pid)};PAGE={json.dumps(pid + '/alpha')};drawPicker();drawSide();"
                                  "console.log(JSON.stringify({trig:$('#ptrig').innerHTML,side:$('#side').innerHTML}))")
        button = int(re.search(r"(\d+) changed", out["trig"]).group(1))
        side = sum(int(n) for n in re.findall(r'<span class="n">(\d+)</span>', out["side"]))
        self.assertEqual((button, side), (1, 1))

    # A-9: a plugin both installed and loaded with --plugin-dir is told apart in the menu
    def test_a9_twin_plugins_say_where_they_come_from(self):
        data = self.data([plugin("zz@inline", "zz", ["k"]), plugin("zz@market", "zz", ["k"]),
                          plugin("solo@inline", "solo", ["k"])],
                         [row("zz@inline", "k"), row("zz@market", "k"), row("solo@inline", "k")],
                         [{"id": p + "/", "plugin": p, "title": "Other settings", "keys": ["k"]}
                          for p in ("zz@inline", "zz@market", "solo@inline")])
        out = self.run_page(data, "PLUG='zz@market';drawPicker();"
                                  "console.log(JSON.stringify({trig:$('#ptrig').innerHTML,menu:$('#pdd')._html.join('')}))")
        self.assertIn("loaded with --plugin-dir", out["menu"])
        self.assertIn("installed from market", out["menu"])
        self.assertEqual(out["menu"].count("installed from") + out["menu"].count("loaded with"), 2)
        self.assertIn("installed from market", out["trig"])

    # A-4: a setting whose declaration is wrong shows why, and draws no control
    def test_a4_a_setting_with_a_problem_shows_it(self):
        pid = "badopts@inline"
        r = row(pid, "k", problem="its options in plugin.json are not a list of text")
        data = self.data([plugin(pid, "badopts", ["k"])], [r],
                         [{"id": pid + "/", "plugin": pid, "title": "Other settings", "keys": ["k"]}])
        out = self.run_page(data, f"PLUG={json.dumps(pid)};PAGE={json.dumps(pid + '/')};drawMain();"
                                  "console.log(JSON.stringify({main:$('#main').innerHTML}))")
        self.assertIn("cannot be shown or saved", out["main"])
        self.assertNotIn("data-in", out["main"])


if __name__ == "__main__":
    unittest.main()
