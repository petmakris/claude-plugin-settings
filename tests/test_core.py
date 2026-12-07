import hashlib
import io
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from unittest import mock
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
        write(f"{self.looks}/.claude-plugin/plugin.json", {"name": "looks", "version": "1.2.0",
                                                           "author": {"name": "Ada"}, "userConfig": {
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
        self.assertEqual([p["id"] for p in s["plugins"]], ["looks@inline", "tools@market", "gone@market"])
        self.assertEqual(s["plugins"][2]["keys"], [])  # its folder is gone: listed with a reason, no settings
        looks = s["plugins"][0]
        self.assertEqual((looks["owner"], looks["version"]), ("Ada", "1.2.0"))
        rows = {r["id"]: r for r in s["rows"]}
        self.assertEqual(rows["looks@inline:backdrop"]["users"], ["house"])
        self.assertEqual(rows["tools@market:backdrop"]["users"], ["paint"])
        self.assertEqual(rows["looks@inline:grain"]["users"], ["house", "talk"])
        self.assertEqual(rows["looks@inline:width"]["variables"], ["LOOKS_WIDTH"])
        self.assertEqual(rows["looks@inline:backdrop"]["value"], "mist")
        self.assertFalse(rows["looks@inline:backdrop"]["changed"])
        self.assertIs(rows["looks@inline:token"]["stored"], False)

    def test_pages_are_per_plugin(self):
        pages = {p["id"]: p for p in self.state()["pages"]}
        self.assertNotIn("shared", pages)
        self.assertEqual(pages["looks@inline/house"]["keys"], ["backdrop", "width"])
        self.assertEqual(pages["looks@inline/"]["keys"], ["grain", "loud", "token"])
        self.assertEqual(pages["tools@market/paint"]["keys"], ["backdrop"])
        self.assertEqual({p["plugin"] for p in pages.values()}, {"looks@inline", "tools@market"})

    def test_skills_outside_a_plugin(self):
        write(f"{self.home}/.claude/skills/notes/SKILL.md", "---\nname: notes\ndescription: Keep notes.\n---\nbody")
        os.makedirs(f"{self.home}/.claude/skills/empty")  # no SKILL.md: not a skill
        loose = self.state()["loose"]
        self.assertEqual([(x["name"], x["description"]) for x in loose], [("notes", "Keep notes.")])

    def test_new_setting_shows_with_no_change(self):
        man = read(f"{self.looks}/.claude-plugin/plugin.json")
        man["userConfig"]["fresh"] = {"type": "string", "default": "a"}
        write(f"{self.looks}/.claude-plugin/plugin.json", man)
        self.assertIn("fresh", [r["key"] for r in self.state()["rows"]])


class SaveTest(Fixture):
    def test_a_key_two_plugins_declare_saves_to_one_only(self):
        self.apply("backdrop", ["looks@inline"], "frost")
        link = f"{self.home}/.claude-work/settings.json"
        self.assertTrue(os.path.islink(link))
        data = read(link)
        self.assertEqual(data["model"], "x")
        self.assertEqual(data["pluginConfigs"]["looks@inline"]["options"]["backdrop"], "frost")
        self.assertNotIn("tools@market", data["pluginConfigs"])
        rows = {r["id"]: r for r in self.state()["rows"]}
        self.assertTrue(rows["looks@inline:backdrop"]["changed"])
        self.assertEqual(rows["tools@market:backdrop"]["value"], "mist")

    def test_reset_removes_the_value(self):
        self.apply("backdrop", ["looks@inline"], "frost")
        self.apply("backdrop", ["looks@inline"], reset=True)
        self.assertNotIn("pluginConfigs", read(self.main["settings"]))


class BrowseTest(Fixture):
    def test_lists_folders_from_home(self):
        os.makedirs(f"{self.home}/logs/brew")
        write(f"{self.home}/logs/today.txt", "x")
        d = core.browse("~/logs", self.home)
        self.assertEqual((d["shown"], d["exists"], d["is_dir"]), ("~/logs", True, True))
        self.assertEqual(d["entries"], [{"name": "brew", "dir": True}])
        self.assertEqual(core.browse("~/logs", self.home, files=True)["entries"][-1], {"name": "today.txt", "dir": False})
        self.assertEqual(d["parent_shown"], "~")

    def test_hidden_and_missing(self):
        self.assertNotIn(".claude", [e["name"] for e in core.browse("~", self.home)["entries"]])
        self.assertIn(".claude", [e["name"] for e in core.browse("~", self.home, hidden=True)["entries"]])
        gone = core.browse("~/not/yet", self.home)
        self.assertEqual((gone["exists"], gone["entries"]), (False, []))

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
        self.assertIn("/wa/webawesome.loader.js", html)
        with urllib.request.urlopen(self.base + "/wa/webawesome.loader.js") as r:
            self.assertIn("javascript", r.headers["Content-Type"])
        for bad in ("/wa/../server.py", "/wa/%2e%2e/server.py", "/wa/styles/missing.css", "/wa/LICENSE.md"):
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(self.base + bad)
        with urllib.request.urlopen(self.base + "/api/browse?path=~") as r:
            self.assertTrue(json.load(r)["is_dir"])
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


def page_text():
    return server.page_html()


class GuardTest(Fixture):
    """One test per problem the bulldozer run of 7 December 2026 found."""

    def check(self, *args):
        out, err = io.StringIO(), io.StringIO()
        from contextlib import redirect_stderr
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["check", *args])
        return code, out.getvalue() + err.getvalue()

    # J3-1: an invalid settings.json is reported, not shown as "nothing saved"
    def test_invalid_settings_is_reported_and_named_on_save(self):
        write(self.main["settings"], '{"pluginConfigs": {"looks@inline": {"options": {"grain": "strong"}}},')
        problem = self.state()["settings_problem"]
        self.assertIn("is not valid JSON", problem)
        with self.assertRaises(ValueError) as e:
            self.apply("grain", ["looks@inline"], "plain")
        self.assertIn("settings.json is not valid JSON", str(e.exception))

    def test_empty_settings_saves_like_a_new_file(self):
        write(self.main["settings"], "")
        self.assertEqual(self.state()["settings_problem"], "")
        self.apply("grain", ["looks@inline"], "plain")
        self.assertEqual(read(self.main["settings"])["pluginConfigs"]["looks@inline"]["options"], {"grain": "plain"})

    # J3-2: a read-only settings.json is never replaced
    def test_read_only_settings_is_not_replaced(self):
        if os.geteuid() == 0:
            self.skipTest("root can write any file")
        path = self.main["settings"]
        with open(path) as f:
            before = f.read()
        os.chmod(path, 0o444)
        self.addCleanup(os.chmod, path, 0o644)
        with self.assertRaises(PermissionError) as e:
            self.apply("grain", ["looks@inline"], "plain")
        self.assertIn("read-only", str(e.exception))
        with open(path) as f:
            self.assertEqual(f.read(), before)

    # J4-3: a directory or file value is saved with ~ expanded, as Claude Code does not expand it
    def test_directory_value_is_saved_without_tilde(self):
        man = read(f"{self.looks}/.claude-plugin/plugin.json")
        man["userConfig"]["where"] = {"type": "directory", "default": "~"}
        write(f"{self.looks}/.claude-plugin/plugin.json", man)
        os.makedirs(f"{self.home}/work")
        old = os.environ.get("HOME")
        os.environ["HOME"] = self.home
        self.addCleanup(lambda: os.environ.__setitem__("HOME", old) if old else os.environ.pop("HOME"))
        self.apply("where", ["looks@inline"], "~/work")
        self.assertEqual(read(self.main["settings"])["pluginConfigs"]["looks@inline"]["options"]["where"],
                         f"{self.home}/work")

    def test_picker_hands_back_the_full_path(self):
        self.assertIn('PK.kind==="dir"?PK.at.path:fullPath(PK.picked)', page_text())

    # J4-1 and J4-2: a declared folder that does not exist stops Save, and a wrong kind says so
    def test_wrong_kind_of_path_is_named(self):
        from claude_plugin_settings import check_settings
        write(f"{self.home}/afile", "x")
        self.assertEqual(check_settings.value_faults({"type": "directory"}, f"{self.home}/afile"),
                         [f"{self.home}/afile is a file, not a directory"])
        self.assertEqual(check_settings.value_faults({"type": "file"}, self.home),
                         [f"{self.home} is a directory, not a file"])

    def test_missing_declared_folder_blocks_save_on_the_page(self):
        html = page_text()
        self.assertIn("This setting needs a ${word} that exists", html)
        self.assertIn("block(true)", html)

    # J5-1: a plugin whose plugin.json cannot be used says why
    def test_unusable_plugin_json_is_explained(self):
        bad = f"{self.home}/plugins/bad"
        write(f"{bad}/.claude-plugin/plugin.json", '{"name": "bad", "userConfig": {')
        listed = f"{self.home}/plugins/listed"
        write(f"{listed}/.claude-plugin/plugin.json", {"name": "listed", "userConfig": ["a"]})
        plain = f"{self.home}/plugins/plain"
        os.makedirs(plain)
        s = core.state(self.main, [bad, listed, plain], self.storage)
        problems = {p["name"]: p["problem"] for p in s["plugins"]}
        self.assertIn("not valid JSON", problems["bad"])
        self.assertIn("userConfig", problems["listed"])
        self.assertEqual(problems["plain"], "")
        self.assertIn("x.problem", page_text())

    # J6-1: the loose-skills page names this account's own folder
    def test_loose_skills_folder_is_the_accounts_own(self):
        html = page_text()
        self.assertNotIn('"~/.claude/skills"', html)
        self.assertIn('s.account.folders[0]+"/skills"', html)

    # J6-2: a folded YAML description is read whole
    def test_folded_description_is_read(self):
        write(f"{self.home}/.claude/skills/fold/SKILL.md",
              "---\nname: fold\ndescription: >\n  Keeps notes\n  for later.\nother: x\n---\nbody")
        loose = {x["name"]: x["description"] for x in self.state()["loose"]}
        self.assertEqual(loose["fold"], "Keeps notes for later.")

    # J7-1: a secret of only spaces is refused, and spaces around one are dropped
    def test_secret_of_spaces_is_refused_and_trimmed(self):
        with self.assertRaises(ValueError):
            self.apply("token", ["looks@inline"], "   ")
        self.apply("token", ["looks@inline"], " s3cret\n")
        creds = read(f"{self.home}/.claude/.credentials.json")
        self.assertEqual(creds["pluginSecrets"]["looks@inline"]["token"], "s3cret")

    # J8-1 to J8-4: the check names the file instead of printing a traceback
    def test_check_wrong_shapes_give_a_message_not_a_traceback(self):
        listed = f"{self.home}/plugins/listed"
        write(f"{listed}/.claude-plugin/plugin.json", {"name": "listed", "userConfig": ["a"]})
        code, out = self.check(listed, "--settings", self.main["settings"])
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", out)
        self.assertIn("userConfig", out)
        for bad in ([], {"pluginConfigs": {"looks@inline": "x"}}, {"pluginConfigs": {"looks@inline": {"options": []}}}):
            write(self.main["settings"], bad)
            code, out = self.check(self.looks, "--settings", self.main["settings"], "--credentials", f"{self.home}/none.json")
            self.assertEqual(code, 2, out)
            self.assertIn("settings.json", out)
        write(self.main["settings"], {})
        write(f"{self.home}/creds.json", [1])
        code, out = self.check(self.looks, "--settings", self.main["settings"], "--credentials", f"{self.home}/creds.json")
        self.assertIn("unknown", out)
        man = read(f"{self.looks}/.claude-plugin/plugin.json")
        man["userConfig"]["width"]["min"] = "10"
        write(f"{self.looks}/.claude-plugin/plugin.json", man)
        code, out = self.check(self.looks, "--settings", self.main["settings"], "--credentials", f"{self.home}/none.json")
        self.assertIn("is not a number", out)

    # J8-5: a settings file that is not there is said, never a silent "ok"
    def test_check_says_when_settings_is_missing(self):
        code, out = self.check(self.looks, "--settings", f"{self.home}/typo.json")
        self.assertEqual(code, 2)
        self.assertIn("typo.json does not exist", out)
        env = {"CLAUDE_CONFIG_DIR": f"{self.home}/.claude-new", "HOME": self.home}
        from claude_plugin_settings import check_settings
        out = io.StringIO()
        with redirect_stdout(out):
            check_settings.main([self.looks, "--credentials", f"{self.home}/none.json"], env)
        self.assertIn("does not exist yet, so nothing is saved", out.getvalue())

    # J8-A1: the check prints a saved value as it is, not as \\u escapes
    def test_check_prints_unicode_as_it_is(self):
        self.apply("grain", ["looks@inline"], "soft")
        data = read(self.main["settings"])
        data["pluginConfigs"]["looks@inline"]["options"]["backdrop"] = "mist"
        man = read(f"{self.looks}/.claude-plugin/plugin.json")
        man["userConfig"]["hello"] = {"type": "string", "default": "x"}
        write(f"{self.looks}/.claude-plugin/plugin.json", man)
        data["pluginConfigs"]["looks@inline"]["options"]["hello"] = "Grüße 日本"
        write(self.main["settings"], data)
        code, out = self.check(self.looks, "--settings", self.main["settings"], "--credentials", f"{self.home}/none.json")
        self.assertIn('hello = "Grüße 日本"', out)

    # J9-1 and J9-3: the hash keeps "+", an unknown account falls back, a hash edit is followed
    def test_page_hash_handling(self):
        html = page_text()
        self.assertNotIn("new URLSearchParams(location.hash", html)
        self.assertIn("decodeURIComponent", html)
        self.assertIn('addEventListener("hashchange"', html)
        self.assertIn("r.status===404&&ACCOUNT", html)

    # J1-2, J2-1: rows fit a 390 px screen; a long default does not make a wide Reset button
    def test_page_fits_a_phone(self):
        html = page_text()
        self.assertIn(".grid{grid-template-columns:minmax(0,1fr)}", html)
        self.assertIn(".row{grid-template-columns:minmax(0,1fr)", html)
        self.assertIn('Reset to ${short?esc(def):"the default"}', html)
        # the input takes its own line on a phone; the rule must outrank ".edit>wa-input{flex:1}"
        self.assertIn(".row .edit>wa-input,.row .edit>wa-number-input,.row .edit>wa-textarea{flex-basis:100%}", html)

    # J3-1 on the page
    def test_page_shows_the_settings_problem(self):
        self.assertIn("s.settings_problem", page_text())


class GuardServerTest(ServerTest):
    # J10-1: a proxy that rewrites Host but sends X-Forwarded-Host can save; a refusal says why
    def test_proxy_host_and_refusal_message(self):
        body = {"account": "default+work", "key": "grain", "plugins": ["looks@inline"], "value": "strong"}
        code, out = self.post(body, {"X-Settings-Page": "1", "Origin": "https://claude-settings.example.com",
                                     "X-Forwarded-Host": "claude-settings.example.com"})
        self.assertEqual(code, 200, out)
        code, out = self.post(body, {"X-Settings-Page": "1", "Origin": "https://claude-settings.example.com"})
        self.assertEqual(code, 403)
        self.assertIn("pass the Host header", out["error"])

    # R-1: a web site that points its own name at this computer (DNS rebinding) can neither read
    # nor save; this computer's names and the names given with --allow-host still work
    def test_unknown_host_is_refused(self):
        port = self.httpd.server_address[1]
        body = {"account": "default+work", "key": "grain", "plugins": ["looks@inline"], "value": "strong"}
        evil = f"attacker.example:{port}"
        code, out = self.post(body, {"Host": evil, "X-Settings-Page": "1", "Origin": "http://" + evil})
        self.assertEqual(code, 403, out)
        self.assertIn("--allow-host attacker.example", out["error"])
        for path in ("/", "/api/state?account=solo", "/api/browse?path=~"):
            req = urllib.request.Request(self.base + path, headers={"Host": evil})
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(req)
            self.assertEqual(caught.exception.code, 403, path)
        for name in (f"localhost:{port}", f"LOCALHOST:{port}", f"[::1]:{port}", socket.gethostname()):
            req = urllib.request.Request(self.base + "/api/state?account=solo", headers={"Host": name})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.status, 200, name)
        self.httpd.RequestHandlerClass.allowed_hosts = server.known_hosts(
            "127.0.0.1", ["https://claude-settings.example.com", "other.example:443"])
        for name in ("claude-settings.example.com", "other.example"):
            code, out = self.post(body, {"Host": name, "X-Settings-Page": "1", "Origin": "https://" + name})
            self.assertEqual(code, 200, (name, out))
        self.assertEqual(self.post(body, {"Host": evil, "X-Settings-Page": "1"})[0], 403)
        self.assertNotIn("attacker.example", server.known_hosts("0.0.0.0"))

    def test_allow_host_reaches_the_server(self):
        seen = {}
        with mock.patch.object(server, "serve", lambda *a, **k: seen.update(k) or 0):
            cli.main(["--port", "1", "--allow-host", "a.example", "--allow-host", "b.example"])
        self.assertEqual(seen["allow_hosts"], ["a.example", "b.example"])


if __name__ == "__main__":
    unittest.main()
