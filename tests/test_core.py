import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer

from claude_plugin_settings import cli, core, server


def write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if isinstance(obj, str):
            f.write(obj)
        else:
            json.dump(obj, f, indent=2)


def read(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


LOOK = {"type": "string", "title": "Backdrop look", "default": "mist",
        "options": ["mist", "haze", "frost", "snow", "slate", "storm"]}


class Fixture(unittest.TestCase):
    """A home folder with three accounts and two plugins, all temporary."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="cps-test-")
        self.addCleanup(shutil.rmtree, self.home)
        h = self.home
        write(f"{h}/.claude/settings.json", {"model": "x", "pluginConfigs": None,
                                             "enabledPlugins": {"tools@market": True}})
        os.makedirs(f"{h}/.claude-work")
        os.symlink(f"{h}/.claude/settings.json", f"{h}/.claude-work/settings.json")
        write(f"{h}/.claude-solo/settings.json", {})
        os.makedirs(f"{h}/.claude-notanaccount")  # empty: not an account

        self.looks = f"{h}/plugins/looks"
        write(f"{self.looks}/.claude-plugin/plugin.json", {"name": "looks", "userConfig": {
            "backdrop": LOOK,
            "grain": {"type": "string", "default": "soft", "options": ["plain", "soft", "strong"]},
            "width": {"type": "number", "default": 80, "min": 10, "max": 200},
            "loud": {"type": "boolean", "default": False},
            "token": {"type": "string", "sensitive": True, "title": "Token"},
        }})
        write(f"{self.looks}/skills/house/SKILL.md", "Use bd-${user_config.backdrop} and ${user_config.grain}.")
        write(f"{self.looks}/skills/house/more.md", "width ${user_config.width}")
        write(f"{self.looks}/skills/talk/SKILL.md", "grain ${user_config.grain}")
        write(f"{self.looks}/hooks/settings-env.json", {"width": "LOOKS_WIDTH"})

        cache = f"{h}/.claude/plugins/cache/market/tools/1.0"
        write(f"{cache}/.claude-plugin/plugin.json", {"name": "tools", "userConfig": {"backdrop": LOOK}})
        write(f"{cache}/commands/paint.md", "on ${user_config.backdrop}")
        write(f"{h}/.claude/plugins/installed_plugins.json", {"version": 2, "plugins": {
            "tools@market": [{"scope": "user", "installPath": cache}],
            "gone@market": [{"scope": "user", "installPath": f"{h}/nowhere"}],
        }})
        self.accounts = core.find_accounts(h)
        self.main = self.accounts[0]

    def storage(self, folder):
        return core.Storage(folder, platform="linux", home=self.home)

    def state(self):
        return core.state(self.main, [self.looks], self.storage)

    def apply(self, key, ids, value=None, reset=False):
        return core.apply(self.main, [self.looks], key, ids, value, reset, self.storage)


class AccountsTest(Fixture):
    def test_groups_accounts_that_share_settings(self):
        self.assertEqual([a["id"] for a in self.accounts], ["default+work", "solo"])
        self.assertEqual(self.main["settings"], os.path.realpath(f"{self.home}/.claude/settings.json"))
        self.assertEqual(len(self.main["folders"]), 2)

    def test_keychain_service_names(self):
        self.assertEqual(core.keychain_service(f"{self.home}/.claude", self.home), "Claude Code-credentials")
        other = f"{self.home}/.claude-work"
        want = "Claude Code-credentials-" + hashlib.sha256(other.encode()).hexdigest()[:8]
        self.assertEqual(core.keychain_service(other, self.home), want)


class StateTest(Fixture):
    def test_reads_plugins_keys_and_users(self):
        s = self.state()
        self.assertEqual([p["id"] for p in s["plugins"]], ["looks@inline", "tools@market"])
        rows = {r["key"]: r for r in s["rows"]}
        self.assertEqual(rows["backdrop"]["plugins"], ["looks@inline", "tools@market"])
        self.assertEqual(rows["backdrop"]["users"], ["house", "paint"])
        self.assertEqual(rows["grain"]["users"], ["house", "talk"])
        self.assertEqual(rows["width"]["variables"], ["LOOKS_WIDTH"])
        self.assertEqual(rows["backdrop"]["value"], "mist")
        self.assertFalse(rows["backdrop"]["changed"])
        self.assertIs(rows["token"]["stored"], False)

    def test_pages(self):
        pages = {p["id"]: p["keys"] for p in self.state()["pages"]}
        self.assertEqual(pages["shared"], ["backdrop"])
        self.assertEqual(pages["looks@inline/house"], ["width"])
        self.assertEqual(pages["looks@inline/"], ["grain", "loud", "token"])
        self.assertNotIn("tools@market/paint", pages)

    def test_new_setting_shows_with_no_change(self):
        man = read(f"{self.looks}/.claude-plugin/plugin.json")
        man["userConfig"]["fresh"] = {"type": "string", "default": "a"}
        write(f"{self.looks}/.claude-plugin/plugin.json", man)
        self.assertIn("fresh", [r["key"] for r in self.state()["rows"]])


class SaveTest(Fixture):
    def test_shared_key_saves_to_each_plugin_through_the_link(self):
        self.apply("backdrop", ["looks@inline", "tools@market"], "frost")
        link = f"{self.home}/.claude-work/settings.json"
        self.assertTrue(os.path.islink(link))
        data = read(link)
        self.assertEqual(data["model"], "x")
        self.assertEqual(data["pluginConfigs"]["looks@inline"]["options"]["backdrop"], "frost")
        self.assertEqual(data["pluginConfigs"]["tools@market"]["options"]["backdrop"], "frost")
        row = {r["key"]: r for r in self.state()["rows"]}["backdrop"]
        self.assertTrue(row["changed"])
        self.assertFalse(row["differs"])

    def test_reset_removes_the_value(self):
        self.apply("backdrop", ["looks@inline", "tools@market"], "frost")
        self.apply("backdrop", ["looks@inline", "tools@market"], reset=True)
        self.assertNotIn("pluginConfigs", read(self.main["settings"]))

    def test_types_are_saved_as_claude_code_reads_them(self):
        self.apply("width", ["looks@inline"], "120")
        self.apply("loud", ["looks@inline"], True)
        opts = read(self.main["settings"])["pluginConfigs"]["looks@inline"]["options"]
        self.assertEqual(opts, {"width": 120, "loud": True})

    def test_rejects_bad_values_and_unknown_keys(self):
        with self.assertRaises(ValueError):
            self.apply("backdrop", ["looks@inline"], "neon")
        with self.assertRaises(ValueError):
            self.apply("width", ["looks@inline"], "500")
        with self.assertRaises(KeyError):
            self.apply("nope", ["looks@inline"], "x")
        with self.assertRaises(KeyError):
            self.apply("backdrop", ["other@x"], "mist")

    def test_keeps_file_mode(self):
        os.chmod(self.main["settings"], 0o600)
        self.apply("grain", ["looks@inline"], "strong")
        self.assertEqual(os.stat(self.main["settings"]).st_mode & 0o777, 0o600)

    def test_secret_goes_to_every_folder_never_to_settings(self):
        write(f"{self.home}/.claude/.credentials.json", {"claudeAiOauth": {"t": 1}})
        self.apply("token", ["looks@inline"], "s3cret")
        for folder in self.main["folders"]:
            creds = read(f"{folder}/.credentials.json")
            self.assertEqual(creds["pluginSecrets"]["looks@inline"]["token"], "s3cret")
        self.assertEqual(read(f"{self.home}/.claude/.credentials.json")["claudeAiOauth"], {"t": 1})
        self.assertEqual(os.stat(f"{self.home}/.claude-work/.credentials.json").st_mode & 0o777, 0o600)
        with open(self.main["settings"]) as f:
            self.assertNotIn("s3cret", f.read())
        self.assertNotIn("s3cret", json.dumps(self.state()))
        self.assertTrue({r["key"]: r for r in self.state()["rows"]}["token"]["stored"])
        self.apply("token", ["looks@inline"], reset=True)
        self.assertNotIn("pluginSecrets", read(f"{self.home}/.claude/.credentials.json"))

    def test_keychain_write_goes_on_stdin(self):
        calls = []

        class Done:
            returncode = 0
            stdout = json.dumps({"claudeAiOauth": {"t": 1}})
            stderr = ""

        def run(argv, **kw):
            calls.append((argv, kw.get("input")))
            return Done()

        st = core.Storage(f"{self.home}/.claude", platform="darwin", run=run, user="u", home=self.home)
        st.set("looks@inline", "token", "s3cret")
        argv, stdin = calls[-1]
        self.assertEqual(argv, ["security", "-i"])
        self.assertNotIn("s3cret", " ".join(argv))
        hexed = stdin.split('-X "')[1].split('"')[0]
        stored = json.loads(bytes.fromhex(hexed))
        self.assertEqual(stored["pluginSecrets"]["looks@inline"]["token"], "s3cret")
        self.assertEqual(stored["claudeAiOauth"], {"t": 1})
        self.assertIn('-s "Claude Code-credentials"', stdin)


class ServerTest(Fixture):
    def setUp(self):
        super().setUp()
        handler = type("H", (server.Handler,), {"plugin_dirs": (self.looks,), "home": self.home})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def post(self, body, headers=None):
        req = urllib.request.Request(self.base + "/api/set", data=json.dumps(body).encode(),
                                     headers=headers or {}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_page_and_state(self):
        with urllib.request.urlopen(self.base + "/") as r:
            html = r.read().decode()
        self.assertIn("Claude settings", html)
        self.assertIn("--bd-base", html)  # backdrop's CSS is bundled in
        self.assertNotIn("<select", html)
        with urllib.request.urlopen(self.base + "/api/state?account=solo") as r:
            data = json.load(r)
        self.assertEqual(data["state"]["account"]["id"], "solo")
        self.assertEqual([a["id"] for a in data["accounts"]], ["default+work", "solo"])

    def test_save_needs_the_page_header_and_same_origin(self):
        body = {"account": "default+work", "key": "grain", "plugins": ["looks@inline"], "value": "strong"}
        self.assertEqual(self.post(body)[0], 403)
        host = self.base.split("//")[1]
        self.assertEqual(self.post(body, {"X-Settings-Page": "1", "Origin": "https://evil.example"})[0], 403)
        code, out = self.post(body, {"X-Settings-Page": "1", "Origin": "http://" + host})
        self.assertEqual(code, 200, out)
        self.assertEqual(out["names"], ["default", "work"])
        self.assertEqual(read(self.main["settings"])["pluginConfigs"]["looks@inline"]["options"]["grain"], "strong")
        code, out = self.post(dict(body, value="loud"), {"X-Settings-Page": "1"})
        self.assertEqual(code, 400)


class CliTest(Fixture):
    def test_check_is_the_plugin_check(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["check", self.looks, "--settings", self.main["settings"],
                             "--credentials", f"{self.home}/none.json"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn('backdrop = "mist"  [default]', out.getvalue())


if __name__ == "__main__":
    unittest.main()
