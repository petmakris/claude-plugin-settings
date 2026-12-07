"""Guard tests for the findings the final job of the review fixed (ids in its report)."""
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from claude_plugin_settings import cli, core, server

try:
    from test_core import Fixture, read, write
except ImportError:  # run as the tests package
    from tests.test_core import Fixture, read, write


class CheckTest(Fixture):
    def check(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["check", *args])
        return code, out.getvalue() + err.getvalue()

    # A-14: exit 2 when the check cannot run, 1 only for a fault found
    def test_a14_exit_codes_tell_cannot_run_from_faults(self):
        creds = f"{self.home}/creds.json"
        write(creds, {})
        self.assertEqual(self.check(f"{self.home}/no-plugin", "--credentials", creds)[0], 2)
        self.assertEqual(self.check(self.looks, "--settings", f"{self.home}/typo.json", "--credentials", creds)[0], 2)
        self.assertEqual(self.check(self.looks, "--settings", self.main["settings"], "--credentials", creds)[0], 0)
        data = read(self.main["settings"])
        data["pluginConfigs"] = {"looks@inline": {"options": {"grain": "nope"}}}
        write(self.main["settings"], data)
        self.assertEqual(self.check(self.looks, "--settings", self.main["settings"], "--credentials", creds)[0], 1)

    # J8-A2: a credentials file of the wrong shape is named, with what is wrong
    def test_j8a2_credentials_of_the_wrong_shape_are_named(self):
        creds = f"{self.home}/creds.json"
        for data, words in (([1], "does not hold a JSON object"), ({"pluginSecrets": []}, "pluginSecrets in"),
                            ({"pluginSecrets": {"looks@inline": "x"}}, "pluginSecrets.looks@inline in"),
                            ("{bad", "is not valid JSON")):
            write(creds, data)
            code, out = self.check(self.looks, "--settings", self.main["settings"], "--credentials", creds)
            self.assertIn(words, out, data)
            self.assertIn(creds, out, data)
            self.assertIn("unknown", out, data)

    # J8-F1: a mistyped --credentials path is said, not taken as "no value stored"
    def test_j8f1_missing_credentials_file_is_said(self):
        code, out = self.check(self.looks, "--settings", self.main["settings"], "--credentials", f"{self.home}/typo.json")
        self.assertIn("typo.json does not exist", out)

    # J8-F2: --settings that is a folder is named as such, not a raw OS error
    def test_j8f2_settings_folder_is_named(self):
        code, out = self.check(self.looks, "--settings", self.home, "--credentials", f"{self.home}/c.json")
        self.assertEqual(code, 2)
        self.assertIn("is a folder, not a settings file", out)


class CoreTest(Fixture):
    # J5-2: an installed plugin whose folder is gone is listed with the reason
    def test_j52_gone_plugin_is_listed_with_a_reason(self):
        s = self.state()
        gone = [p for p in s["plugins"] if p["id"] == "gone@market"]
        self.assertEqual(len(gone), 1)
        self.assertEqual(gone[0]["name"], "gone")
        self.assertIn("is gone", gone[0]["problem"])
        self.assertIn("/plugin", gone[0]["problem"])

    # J10-2: a --plugin-dir folder that does not exist is listed with the reason
    def test_j102_missing_plugin_dir_is_listed(self):
        s = core.state(self.main, [self.looks, f"{self.home}/no/such"], self.storage)
        missing = [p for p in s["plugins"] if p["root"] == f"{self.home}/no/such"]
        self.assertEqual(len(missing), 1)
        self.assertIn("does not exist", missing[0]["problem"])
        self.assertEqual(missing[0]["keys"], [])
        err = io.StringIO()
        with mock.patch.object(server, "serve", return_value=0) as serve, redirect_stderr(err):
            cli.main(["--plugin-dir", f"{self.home}/no/such", "--port", "1"])
        self.assertIn(f"{self.home}/no/such", serve.call_args.args[2])
        self.assertIn("is not a folder", err.getvalue())

    # J7-2: the page is told every place a secret is written
    def test_j72_every_secret_place_is_named(self):
        s = self.state()
        self.assertEqual(s["secrets"], [os.path.join(f, ".credentials.json") for f in self.main["folders"]])
        self.assertEqual(len(s["secrets"]), 2)

    # J3-F2: a read-only settings.json is said on arrival, before any save
    def test_j3f2_read_only_settings_is_said_on_arrival(self):
        self.assertEqual(self.state()["settings_locked"], "")
        os.chmod(self.main["settings"], 0o444)
        self.addCleanup(os.chmod, self.main["settings"], 0o644)
        if os.access(self.main["settings"], os.W_OK):
            self.skipTest("running as a user who can write any file")
        self.assertIn("is read-only", self.state()["settings_locked"])

    # J8-A2 in the page's own storage: a credentials file of the wrong shape is refused, never a crash
    def test_j8a2_storage_of_the_wrong_shape_is_refused(self):
        folder = self.main["folders"][0]
        for data in ([1], {"pluginSecrets": []}, {"pluginSecrets": {"looks@inline": "x"}}):
            write(f"{folder}/.credentials.json", data)
            st = self.storage(folder)
            self.assertIsNone(st.stored("looks@inline"), data)
            with self.assertRaises(OSError) as e:
                st.set("looks@inline", "token", "v")
            self.assertIn("not changed", str(e.exception))
            self.assertEqual(read(f"{folder}/.credentials.json"), data)

    # J1-3 / J2-2: removing a value that is not saved leaves settings.json as it is
    def test_reset_of_nothing_leaves_the_file_alone(self):
        with open(self.main["settings"], "rb") as f:
            before = f.read()
        self.apply("grain", ["looks@inline"], reset=True)
        with open(self.main["settings"], "rb") as f:
            self.assertEqual(f.read(), before)


# The page's own script, run in node with a stand-in for the DOM calls it makes.
HARNESS = r"""
const fs=require('fs');
const html=fs.readFileSync(process.argv[2],'utf8');
const script=html.split('<script>')[1].split('</script>')[0];
const els={};
function mk(name){return {_html:[],_kids:[],innerHTML:'',textContent:'',value:'',hidden:false,open:false,checked:false,
  dataset:{},style:{},addEventListener(){},querySelector(s){return el(name+' '+s)},querySelectorAll(){return []},
  insertAdjacentHTML(p,h){this._html.push(h)},append(k){this._kids.push(k)},remove(){},setAttribute(){},focus(){}}}
function el(sel){if(!els[sel])els[sel]=mk(sel);return els[sel]}
global.document={querySelector:el,createElement:()=>mk('new'),body:mk('body')};
global.HIST=[];
global.location={hash:process.env.PAGE_HASH||''};
global.history={replaceState(a,b,u){HIST.push(['replace',u]);location.hash=u},pushState(a,b,u){HIST.push(['push',u]);location.hash=u}};
global.addEventListener=()=>{};global.setTimeout=()=>0;
global.fetch=()=>new Promise(()=>{});global.CSS={escape:s=>s};
eval(script+'\n;'+process.env.PAGE_TEST);
"""


def plugin(pid, name, keys, problem=""):
    return {"id": pid, "name": name, "root": "/p/" + name, "enabled": True, "owner": "", "version": "1",
            "description": "", "keys": keys, "problem": problem}


def row(pid, key, **kw):
    r = {"id": pid + ":" + key, "key": key, "plugin": pid, "title": key, "description": "", "type": "string",
         "options": None, "multiple": False, "min": None, "max": None, "sensitive": False, "required": False,
         "default": "a", "users": [], "variables": [], "value": "a", "saved": False, "changed": False, "problem": ""}
    r.update(kw)
    return r


PID = "every@inline"


def data(rows=None, plugins=None, pages=None, loose=None, secrets=None):
    rows = rows if rows is not None else [row(PID, "greet")]
    plugins = plugins or [plugin(PID, "every", [r["key"] for r in rows])]
    pages = pages or [{"id": PID + "/", "plugin": PID, "title": "Other settings", "keys": [r["key"] for r in rows]}]
    return {"computer": "c", "home": "/h", "accounts": [{"id": "a", "names": ["a"]}], "state": {
        "account": {"id": "a", "names": ["a"], "folders": ["/h/.claude", "/h/.claude-w"],
                    "settings": "/h/.claude/settings.json"},
        "settings_problem": "", "settings_locked": "", "secrets": secrets or ["/h/.claude/.credentials.json"],
        "loose": loose or [], "plugins": plugins, "rows": rows, "pages": pages}}


@unittest.skipUnless(shutil.which("node"), "needs node to run the page's script")
class PageTest(unittest.TestCase):
    def run_page(self, d, code, hash_=""):
        page = os.path.join(os.path.dirname(core.__file__), "static", "page.html")
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(HARNESS)
        self.addCleanup(os.unlink, f.name)
        env = dict(os.environ, PAGE_HASH=hash_, PAGE_TEST="DATA=" + json.dumps(d) + ";ACCOUNT='a';" + code)
        out = subprocess.run(["node", f.name, page], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    # J1-3: an emptied text box goes back to the default; J2-2: so does a value equal to the default
    def test_j13_j22_empty_or_default_value_removes_the_saved_copy(self):
        out = self.run_page(data(), "const r=rowById('every@inline:greet');console.log(JSON.stringify("
                                    "[bodyFor(r,''),bodyFor(r,'  '),bodyFor(r,'a'),bodyFor(r,'b'),"
                                    "bodyFor(Object.assign({},r,{sensitive:true}),'a'),"
                                    "bodyFor(Object.assign({},r,{type:'number',default:5}),5),"
                                    "bodyFor(Object.assign({},r,{multiple:true,default:['x']}),['x'])]))")
        self.assertEqual(out, [{"reset": True}, {"reset": True}, {"reset": True}, {"value": "b"},
                               {"value": "a"}, {"reset": True}, {"reset": True}])

    # J2-2: a copy of the default already in settings.json is shown as such
    def test_j22_saved_copy_of_the_default_is_marked(self):
        d = data([row(PID, "greet", saved=True, changed=False)])
        out = self.run_page(d, "console.log(JSON.stringify(rowHtml(rowById('every@inline:greet'))))")
        self.assertIn("Saved, same as the default", out)
        self.assertIn("data-reset", out)

    # J6-3: the loose-skills list has no meaningless mark; a skill with no description says so
    def test_j63_loose_skills_list_and_empty_description(self):
        d = data(loose=[{"name": "solo", "where": "/h/.claude/skills", "description": ""}])
        out = self.run_page(d, "PLUG='loose';drawSide();drawMain();"
                               "console.log(JSON.stringify({side:$('#side').innerHTML,main:$('#main').innerHTML}))")
        self.assertNotIn("–", out["side"])
        self.assertNotIn("<button", out["side"])
        self.assertIn("solo", out["side"])
        self.assertIn("No description", out["main"])

    # J7-2: the side panel names every file a secret is written to
    def test_j72_side_names_every_secret_place(self):
        d = data(secrets=["/h/.claude/.credentials.json", "/h/.claude-w/.credentials.json"])
        out = self.run_page(d, f"PLUG='{PID}';PAGE='{PID}/';drawSide();console.log(JSON.stringify($('#side').innerHTML))")
        self.assertIn("~/.claude/.credentials.json", out)
        self.assertIn("~/.claude-w/.credentials.json", out)

    # J9-2: a move by a person adds a history entry, so Back and Forward work; a fallback does not
    def test_j92_moves_add_history_entries(self):
        out = self.run_page(data(), f"PLUG='{PID}';PAGE='{PID}/';writeHash();go();PAGE='x';writeHash();"
                                    "writeHash();console.log(JSON.stringify(HIST.map(h=>h[0])))", "#a=a")
        self.assertEqual(out, ["replace", "push"])

    # J9-4: text typed but not saved is drawn again after a redraw; a secret never is
    def test_j94_typed_text_survives_a_redraw(self):
        d = data([row(PID, "greet"), row(PID, "token", sensitive=True, stored=False)])
        out = self.run_page(d, "const r=rowById('every@inline:greet'),t=rowById('every@inline:token');"
                               "setDraft(r,'half typed');setDraft(t,'secret');"
                               "console.log(JSON.stringify({g:control(r),t:control(t),d:DRAFTS}))")
        self.assertIn('value="half typed"', out["g"])
        self.assertNotIn("secret", out["t"])
        self.assertEqual(list(out["d"]), ["a|every@inline:greet"])

    # J9-4: a row with a restored draft is wired without an error, and its Save is enabled
    def test_j94_row_with_a_draft_is_wired(self):
        for key, kw in (("greet", {}), ("dir", {"type": "directory", "default": "/h"})):
            d = data([row(PID, key, **kw)])
            out = self.run_page(d, f"const r=rowById('every@inline:{key}');setDraft(r,'typed');const e=el('row');"
                                   "e.querySelector('[data-in]').value='typed';wire(e,r);"
                                   "console.log(JSON.stringify(e.querySelector('[data-save]').disabled))")
            self.assertIs(out, False, key)

    # J9-5: an address that names a plugin or page that is not here says so
    def test_j95_unknown_place_in_the_address_is_said(self):
        d = data(plugins=[plugin(PID, "every", ["greet"]), plugin("bare@inline", "bare", [])])
        cases = {"nope@x": "There is no plugin nope@x", "bare@inline": "bare has no settings"}
        for asked, words in cases.items():
            out = self.run_page(d, f"PLUG={json.dumps(asked)};PAGE='';ASKED={{p:{json.dumps(asked)},s:''}};"
                                   "console.log(JSON.stringify({note:pickPlace(),plug:PLUG}))")
            self.assertIn(words, out["note"])
            self.assertEqual(out["plug"], PID)
        out = self.run_page(d, f"PLUG='{PID}';PAGE='{PID}/gone';ASKED={{p:'{PID}',s:'{PID}/gone'}};"
                               "console.log(JSON.stringify({note:pickPlace(),page:PAGE}))")
        self.assertIn("There is no page", out["note"])
        self.assertEqual(out["page"], PID + "/")
        out = self.run_page(d, "PLUG='';PAGE='';ASKED={p:'',s:''};console.log(JSON.stringify(pickPlace()))")
        self.assertEqual(out, "")

    # J3-F1: toasts stack in one column instead of lying on top of each other
    def test_j3f1_toasts_stack(self):
        out = self.run_page(data(), "toast('one');toast('two',true);console.log(JSON.stringify($('#toasts')._kids.length))")
        self.assertEqual(out, 2)
        self.assertIn(".toasts{position:fixed", server.page_html())
        self.assertIn("flex-direction:column", server.page_html().split(".toasts{")[1].split("}")[0])

    # J3-F2: the page says a read-only settings.json before a save is tried
    def test_j3f2_read_only_notice_on_the_page(self):
        d = data()
        d["state"]["settings_locked"] = "/h/.claude/settings.json is read-only, so a save to this account is refused."
        out = self.run_page(d, f"PLUG='{PID}';PAGE='{PID}/';drawMain();console.log(JSON.stringify($('#main').innerHTML))")
        self.assertIn("is read-only", out)
        self.assertIn('variant="warning"', out)

    # J4-F1: a plain text setting that holds a file where a folder looks expected is a warning, not a red fault
    def test_j4f1_plain_text_path_of_the_other_kind_is_a_warning(self):
        html = server.page_html()
        self.assertIn('else if(d.exists&&strict){ps.className="pathstate bad"', html)
        self.assertIn("The setting is plain text, so it is saved as typed.", html)


if __name__ == "__main__":
    unittest.main()
