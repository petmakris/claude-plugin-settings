"""Find Claude accounts, their plugins and settings, and save a setting.

Claude Code keeps a plugin's settings (its `userConfig`) in two places:

- `pluginConfigs.<plugin id>.options.<key>` in the account's `settings.json`;
- `pluginSecrets.<plugin id>.<key>` in its secure storage for a sensitive
  setting: the file `.credentials.json` in the account folder on Linux, the
  login keychain on macOS.

This module reads and writes the same places. Python 3.9 standard library only.
"""
import glob
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager

from . import check_settings

USES_RE = re.compile(r"\$\{user_config\.([A-Za-z0-9_]+)\}")
TEXT_SUFFIXES = (".md", ".markdown", ".txt")


# ---------------------------------------------------------------- accounts

def account_name(folder, home):
    """`~/.claude` is the default account; `~/.claude-work` is `work`."""
    base = os.path.basename(folder.rstrip(os.sep))
    if os.path.abspath(folder) == os.path.join(home, ".claude"):
        return "default"
    return base[len(".claude-"):] if base.startswith(".claude-") else base


def is_account(folder):
    """A folder Claude Code has used as an account (CLAUDE_CONFIG_DIR)."""
    if not os.path.isdir(folder):
        return False
    marks = ("settings.json", ".claude.json", ".credentials.json", "projects", "plugins")
    return any(os.path.exists(os.path.join(folder, m)) for m in marks)


def find_accounts(home=None):
    """Accounts on this computer, grouped by the settings.json they share.

    Returns a list of dicts: id, names, folders, settings (the real file the
    group's settings.json is, or would be).
    """
    home = home or os.path.expanduser("~")
    folders = [os.path.join(home, ".claude")]
    folders += sorted(glob.glob(os.path.join(home, ".claude-*")))
    groups = {}
    order = []
    for folder in folders:
        if not is_account(folder):
            continue
        real = os.path.realpath(os.path.join(folder, "settings.json"))
        if real not in groups:
            groups[real] = {"names": [], "folders": [], "settings": real}
            order.append(real)
        groups[real]["names"].append(account_name(folder, home))
        groups[real]["folders"].append(os.path.abspath(folder))
    out = []
    for real in order:
        g = groups[real]
        g["id"] = "+".join(g["names"])
        out.append(g)
    return out


def account_by_id(accounts, wanted):
    for a in accounts:
        if a["id"] == wanted:
            return a
    return accounts[0] if accounts and not wanted else None


# ---------------------------------------------------------------- plugins

def read_json(path, fallback=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return fallback


def manifest(root):
    return read_manifest(root)[0]


def read_manifest(root):
    """The plugin's plugin.json as a dict, and why it cannot be used ("" when fine).

    A plugin with no plugin.json is fine: Claude Code does not need one.
    """
    path = os.path.join(root, ".claude-plugin", "plugin.json")
    if not os.path.exists(path):
        return {}, ""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as e:
        return {}, "plugin.json is not valid JSON: " + str(e)
    except OSError as e:
        return {}, "plugin.json cannot be read: " + (e.strerror or str(e))
    if not isinstance(data, dict):
        return {}, "plugin.json does not hold a JSON object"
    return data, ""


def skill_folders(root, man):
    """Where the plugin's skills, commands and agents live."""
    found = [os.path.join(root, "skills"), os.path.join(root, "commands"),
             os.path.join(root, "agents")]
    for field in ("skills", "commands", "agents"):
        extra = man.get(field)
        for p in ([extra] if isinstance(extra, str) else extra or []):
            if isinstance(p, str):
                found.append(os.path.normpath(os.path.join(root, p)))
    seen, out = set(), []
    for p in found:
        if p not in seen and os.path.isdir(p):
            seen.add(p)
            out.append(p)
    return out


def skill_name(folder, path):
    """The skill a file belongs to: the first folder under skills/, else the file."""
    rel = os.path.relpath(path, folder)
    parts = rel.split(os.sep)
    if len(parts) > 1:
        return parts[0]
    return os.path.splitext(parts[0])[0]


def key_users(root, man=None):
    """Map each `${user_config.KEY}` key to the skills whose text has it."""
    man = man if man is not None else manifest(root)
    users = {}
    for folder in skill_folders(root, man):
        for dirpath, dirnames, filenames in os.walk(folder):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                if not fn.endswith(TEXT_SUFFIXES):
                    continue
                path = os.path.join(dirpath, fn)
                try:
                    with open(path, encoding="utf-8", errors="replace") as f:
                        text = f.read()
                except OSError:
                    continue
                for key in set(USES_RE.findall(text)):
                    users.setdefault(key, set()).add(skill_name(folder, path))
    return {k: sorted(v) for k, v in users.items()}


def load_plugin(root, plugin_id=None, enabled=True):
    root = os.path.abspath(os.path.expanduser(root))
    man, problem = read_manifest(root)
    if not os.path.isdir(root):
        problem = (f"{root} is a file, not a plugin folder" if os.path.exists(root)
                   else f"the folder {root} does not exist")
    name = man.get("name") if isinstance(man.get("name"), str) and man.get("name") else os.path.basename(root)
    config = man.get("userConfig") or {}
    if not isinstance(config, dict):
        problem = problem or "userConfig in plugin.json is not an object, so Claude Code reads no settings from it"
        config = {}
    bridge = read_json(os.path.join(root, "hooks", "settings-env.json"), {}) or {}
    author = man.get("author")
    owner = author.get("name") if isinstance(author, dict) else author if isinstance(author, str) else ""
    return {
        "id": plugin_id or name + "@inline",
        "name": name,
        "root": root,
        "enabled": enabled,
        "owner": owner or "",
        "version": str(man.get("version") or ""),
        "description": str(man.get("description") or ""),
        "config": {k: v for k, v in config.items() if isinstance(v, dict)},
        "users": key_users(root, man),
        "variables": bridge if isinstance(bridge, dict) else {},
        "problem": problem,
    }


def installed_plugins(account, settings):
    """Plugins installed through /plugin in any folder of the account group."""
    enabled = (settings.get("enabledPlugins") or {}) if isinstance(settings, dict) else {}
    found, gone = {}, {}
    for folder in account["folders"]:
        data = read_json(os.path.join(folder, "plugins", "installed_plugins.json"), {}) or {}
        listed = data.get("plugins") if isinstance(data, dict) else None
        for pid, entries in (listed if isinstance(listed, dict) else {}).items():
            if pid in found or not isinstance(entries, list):
                continue
            entries = sorted((e for e in entries if isinstance(e, dict)), key=lambda e: e.get("scope") != "user")
            for e in entries:
                path = e.get("installPath")
                if isinstance(path, str) and os.path.isdir(path):
                    found[pid] = path
                    gone.pop(pid, None)
                    break
                if isinstance(path, str) and path:
                    gone.setdefault(pid, path)
    out = [load_plugin(path, pid, bool(enabled.get(pid))) for pid, path in sorted(found.items())]
    for pid, path in sorted(gone.items()):
        # Listed as installed, but its folder is gone: say so rather than leave it out.
        p = load_plugin(path, pid, bool(enabled.get(pid)))
        p["name"] = pid.split("@")[0]
        p["problem"] = f"installed, but its folder {path} is gone. Install it again with /plugin"
        out.append(p)
    return out


def plugins_for(account, plugin_dirs=()):
    settings = read_json(account["settings"], {}) or {}
    plugins = [load_plugin(d) for d in plugin_dirs]
    seen = {p["id"] for p in plugins}
    for p in installed_plugins(account, settings):
        if p["id"] not in seen:
            plugins.append(p)
            seen.add(p["id"])
    return plugins


# ---------------------------------------------------------------- secure storage

def keychain_service(folder, home=None):
    """The macOS keychain item Claude Code keeps an account's secrets in.

    The default account (~/.claude, started without CLAUDE_CONFIG_DIR) uses
    `Claude Code-credentials`; any other folder adds the first 8 hex digits
    of the sha256 of its path, as check_settings.py does.
    """
    home = home or os.path.expanduser("~")
    service = "Claude Code-credentials"
    if os.path.abspath(folder) != os.path.join(home, ".claude"):
        name = unicodedata.normalize("NFC", os.path.abspath(folder))
        service += "-" + hashlib.sha256(name.encode()).hexdigest()[:8]
    return service


@contextmanager
def storage_lock(folder, wait=10.0, stale=15.0):
    """Hold the lock Claude Code takes before it writes its secure storage.

    Claude Code locks `<account folder>/.storage-write` with proper-lockfile:
    the lock is the folder `.storage-write.lock`, made with mkdir, and one
    older than 15 seconds is stale. Taking the same lock means a secret saved
    here never overwrites a token Claude Code is refreshing at that moment.
    """
    lock = os.path.join(folder, ".storage-write.lock")
    deadline = time.monotonic() + wait
    while True:
        try:
            os.mkdir(lock)
            break
        except FileExistsError:
            try:
                age = time.time() - os.stat(lock).st_mtime
            except FileNotFoundError:
                continue
            if age > stale:
                try:
                    os.rmdir(lock)
                except OSError:
                    pass
                continue
            if time.monotonic() > deadline:
                raise OSError(f"Claude Code is writing its secure storage ({lock} is held), "
                              "so the secret was not saved. Try again.")
            time.sleep(0.1)
    try:
        yield
    finally:
        try:
            os.rmdir(lock)
        except OSError:
            pass


class Storage:
    """Read and write pluginSecrets for one account folder."""

    lock_wait = 10.0

    def __init__(self, folder, platform=None, run=None, user=None, home=None):
        self.folder = folder
        self.platform = platform or sys.platform
        self.run = run or subprocess.run
        self.user = user or os.environ.get("USER") or "claude-code-user"
        self.home = home

    @property
    def keychain(self):
        return self.platform == "darwin"

    def where(self):
        if self.keychain:
            return "macOS keychain: " + keychain_service(self.folder, self.home)
        return os.path.join(self.folder, ".credentials.json")

    def read(self):
        """The whole credentials object, {} if there is none, None if unreadable or not an object."""
        data = self._read()
        return data if isinstance(data, dict) else None

    def _read(self):
        if not self.keychain:
            path = os.path.join(self.folder, ".credentials.json")
            if not os.path.exists(path):
                return {}
            return read_json(path, None)
        out = self.run(["security", "find-generic-password", "-a", self.user,
                        "-s", keychain_service(self.folder, self.home), "-w"],
                       capture_output=True, text=True, timeout=10)
        if out.returncode != 0:
            return {}
        try:
            return json.loads(out.stdout)
        except ValueError:
            return None

    def write(self, data):
        text = json.dumps(data)
        if not self.keychain:
            write_file(os.path.join(self.folder, ".credentials.json"), text, 0o600)
            return
        # The value goes on stdin, as hex, so it never shows in a process list.
        command = 'add-generic-password -U -a "{}" -s "{}" -X "{}"\n'.format(
            self.user, keychain_service(self.folder, self.home), text.encode().hex())
        out = self.run(["security", "-i"], input=command, capture_output=True,
                       text=True, timeout=10)
        if out.returncode != 0:
            raise OSError("security could not write the keychain: " + (out.stderr or "").strip())

    def stored(self, plugin_id):
        data = self.read()
        if data is None:
            return None
        secrets = data.get("pluginSecrets")
        secrets = {} if secrets is None else secrets
        if not isinstance(secrets, dict):
            return None
        entry = secrets.get(plugin_id)
        entry = {} if entry is None else entry
        return set(entry) if isinstance(entry, dict) else None

    def set(self, plugin_id, key, value):
        """Store a secret, or remove it when value is None."""
        with storage_lock(self.folder, self.lock_wait):
            self._set(plugin_id, key, value)

    def _set(self, plugin_id, key, value):
        data = self.read()
        if data is None:
            raise OSError("cannot read " + self.where() + ": it does not hold a JSON object, so it was not changed")
        secrets = data.get("pluginSecrets")
        secrets = {} if secrets is None else secrets
        entry = (secrets.get(plugin_id) if secrets.get(plugin_id) is not None else {}) if isinstance(secrets, dict) else None
        if not isinstance(entry, dict):
            where = "pluginSecrets" if not isinstance(secrets, dict) else f"pluginSecrets.{plugin_id}"
            raise OSError(f"{where} in {self.where()} is not a JSON object, so it was not changed")
        if value is None:
            entry.pop(key, None)
        else:
            entry[key] = value
        if entry:
            secrets[plugin_id] = entry
        else:
            secrets.pop(plugin_id, None)
        if secrets:
            data["pluginSecrets"] = secrets
        else:
            data.pop("pluginSecrets", None)
        self.write(data)


# ---------------------------------------------------------------- settings.json

def write_file(path, text, mode=None):
    """Write a file in one step: a temporary file next to it, then a rename.

    A link is followed, so a settings.json that links to another account's
    stays a link and the file it points to changes.
    """
    real = os.path.realpath(path)
    folder = os.path.dirname(real)
    if os.path.exists(real) and not os.access(real, os.W_OK):
        raise PermissionError(f"{path} is read-only, so it was not changed")
    if mode is None:
        try:
            mode = os.stat(real).st_mode & 0o777
        except FileNotFoundError:
            mode = 0o600
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_settings(path):
    """An account's settings.json as a dict, and why it cannot be used ("" when fine).

    A missing or empty file holds nothing yet, so it reads as {}.
    """
    try:
        with open(os.path.realpath(path), encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return {}, ""
    except OSError as e:
        return {}, f"{path} cannot be read: {e.strerror or e}"
    if not text.strip():
        return {}, ""
    try:
        data = json.loads(text)
    except ValueError as e:
        return {}, f"{path} is not valid JSON ({e}). Fix the file or remove it, then save again."
    if not isinstance(data, dict):
        return {}, f"{path} does not hold a JSON object. Fix the file or remove it, then save again."
    return data, ""


def settings_locked(path):
    """Why a save to this settings.json would be refused before trying, or ""."""
    real = os.path.realpath(path)
    if os.path.exists(real):
        return "" if os.access(real, os.W_OK) else f"{path} is read-only, so a save to this account is refused."
    folder = os.path.dirname(real)
    if os.path.isdir(folder) and not os.access(folder, os.W_OK):
        return f"{folder} is read-only, so {path} cannot be made and a save to this account is refused."
    return ""


def save_option(settings_path, plugin_id, key, value):
    """Save pluginConfigs.<id>.options.<key>, or remove it when value is None."""
    real = os.path.realpath(settings_path)
    data, problem = read_settings(real)
    if problem:
        raise ValueError(problem.replace(real, settings_path, 1))
    configs, entry, options = config_objects(data, plugin_id, settings_path)
    if value is None and key not in options:
        return  # nothing saved, nothing to remove: the file is left as it is
    if value is None:
        options.pop(key, None)
    else:
        options[key] = value
    if options:
        entry["options"] = options
    else:
        entry.pop("options", None)
    if entry:
        configs[plugin_id] = entry
    else:
        configs.pop(plugin_id, None)
    if configs:
        data["pluginConfigs"] = configs
    else:
        data.pop("pluginConfigs", None)
    write_file(real, json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n")


def config_objects(data, plugin_id, where):
    """pluginConfigs, pluginConfigs.<id> and its options, each a dict ({} when absent).

    Raises ValueError when one of them is there but is not an object: the
    page does not guess what someone meant by it, and never overwrites it.
    """
    out, node, path = [], data, []
    for key in ("pluginConfigs", plugin_id, "options"):
        path.append(key)
        node = node.get(key)
        if node is None:
            node = {}
        elif not isinstance(node, dict):
            raise ValueError(f"{'.'.join(path)} in {where} is not a JSON object. "
                             "Fix the file or remove that entry, then save again.")
        out.append(node)
    return out


def saved_options(settings, plugin_id):
    return config_objects(settings, plugin_id, "settings.json")[2]


# ---------------------------------------------------------------- the model

def coerce(spec, value):
    """Turn a value from the page into what settings.json holds, or raise ValueError."""
    kind = spec.get("type", "string")
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        if value in ("true", "false"):
            return value == "true"
        raise ValueError(f"{value!r} is not true or false")
    if kind == "number":
        if isinstance(value, bool):
            raise ValueError(f"{value!r} is not a number")
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{value!r} is not a number")
        if not math.isfinite(number):
            # JSON has no NaN or Infinity: Claude Code drops a settings.json that holds one.
            raise ValueError(f"{value!r} is not a number")
        value = int(number) if number.is_integer() else number
    elif spec.get("multiple"):
        if not isinstance(value, list):
            raise ValueError("expected a list")
    elif not isinstance(value, str):
        raise ValueError(f"{value!r} is not text")
    elif kind in ("directory", "file") and (value == "~" or value.startswith("~/")):
        # Claude Code puts the value into the skill as it is, without expanding ~.
        value = os.path.expanduser(value)
    faults = check_settings.value_faults(spec, value)
    if faults:
        raise ValueError("; ".join(faults))
    return value


def spec_problem(spec):
    """Why a setting's declaration cannot be shown or saved, or "".

    Claude Code refuses to load a plugin whose options are not a list of text.
    """
    options = spec.get("options")
    if options is not None and not (isinstance(options, list) and all(isinstance(o, str) for o in options)):
        return "its options in plugin.json are not a list of text, so Claude Code does not load the plugin"
    return ""


def row_for(plugin, key, spec, saved, stored):
    """One setting of one plugin, as the page shows it."""
    default = spec.get("default")
    problem = spec_problem(spec)
    row = {
        "id": plugin["id"] + ":" + key,
        "key": key,
        "plugin": plugin["id"],
        "title": spec.get("title") or key,
        "description": spec.get("description") or "",
        "type": spec.get("type", "string"),
        "options": None if problem else spec.get("options"),
        "problem": problem,
        "multiple": bool(spec.get("multiple")),
        "min": spec.get("min"),
        "max": spec.get("max"),
        "sensitive": bool(spec.get("sensitive")),
        "required": bool(spec.get("required")),
        "default": default,
        "users": list(plugin["users"].get(key, [])),
        "variables": [plugin["variables"][key]] if plugin["variables"].get(key) else [],
    }
    if row["sensitive"]:
        row["stored"] = None if stored is None else key in stored
        row["changed"] = bool(row["stored"])
    else:
        has = key in saved
        row["value"] = saved[key] if has else default
        row["saved"] = has
        row["changed"] = has and saved[key] != default
    return row


def loose_skills(account):
    """Skills of the account that belong to no plugin: <account>/skills/<name>/SKILL.md.

    Claude Code gives settings only to plugins, so these have none; the page
    lists them so a person sees why.
    """
    out, seen = [], set()
    for folder in account["folders"]:
        base = os.path.join(folder, "skills")
        real = os.path.realpath(base)
        if real in seen or not os.path.isdir(base):
            continue
        seen.add(real)
        for name in sorted(os.listdir(base)):
            path = os.path.join(base, name, "SKILL.md")
            if not os.path.isfile(path):
                continue
            out.append({"name": name, "where": base, "description": skill_description(path)})
    return out


def skill_description(path):
    """The description line of a SKILL.md's front matter, or ""."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read(8192)
    except OSError:
        return ""
    if not text.startswith("---"):
        return ""
    lines = text.replace("\r\n", "\n").split("\n")[1:]
    for i, line in enumerate(lines):
        if line.startswith("---"):
            break
        if line.startswith("description:"):
            value = line[len("description:"):].strip()
            if value[:1] in (">", "|"):
                # A YAML block: the indented lines that follow hold the text.
                block = []
                for more in lines[i + 1:]:
                    if more.strip() and not more[:1].isspace():
                        break
                    block.append(more.strip())
                return " ".join(b for b in block if b)
            return value.strip("'\"")
    return ""


def state(account, plugin_dirs=(), storage_factory=Storage):
    """Everything the page shows for one account group.

    Each plugin stands alone: its settings are its own rows, saved only to it,
    even when another plugin declares a setting with the same key.
    """
    settings, settings_problem = read_settings(account["settings"])
    plugins = plugins_for(account, plugin_dirs)
    rows = []
    for p in plugins:
        try:
            saved = saved_options(settings, p["id"])
        except ValueError as e:
            saved = {}
            settings_problem = settings_problem or str(e).replace("settings.json", account["settings"], 1)
        stored = None
        if any(s.get("sensitive") for s in p["config"].values()):
            stored = storage_factory(account["folders"][0]).stored(p["id"])
        rows += [row_for(p, key, spec, saved, stored) for key, spec in p["config"].items()]
    return {
        "account": {k: account[k] for k in ("id", "names", "folders", "settings")},
        "settings_problem": settings_problem,
        "settings_locked": "" if settings_problem else settings_locked(account["settings"]),
        # A secret is written to every folder of the group, so the page names each place.
        "secrets": [storage_factory(f).where() for f in account["folders"]],
        "plugins": [{"id": p["id"], "name": p["name"], "root": p["root"], "enabled": p["enabled"],
                     "owner": p["owner"], "version": p["version"], "description": p["description"],
                     "keys": list(p["config"]), "problem": p["problem"]} for p in plugins],
        "rows": rows,
        "pages": make_pages(plugins),
        "loose": loose_skills(account),
    }


def make_pages(plugins):
    """Group each plugin's settings into pages for its menu.

    A key goes on the page of the one skill that uses it; keys no skill or
    several skills use go on the plugin's "Other settings" page.
    """
    pages = []
    for p in plugins:
        per_skill, other = {}, []
        for k in p["config"]:
            users = p["users"].get(k, [])
            if len(users) == 1:
                per_skill.setdefault(users[0], []).append(k)
            else:
                other.append(k)
        for skill in sorted(per_skill):
            pages.append({"id": p["id"] + "/" + skill, "plugin": p["id"], "title": skill,
                          "keys": per_skill[skill]})
        if other:
            pages.append({"id": p["id"] + "/", "plugin": p["id"], "title": "Other settings",
                          "keys": other})
    return pages


def browse(path, home=None, files=False, hidden=False):
    """The folders (and files, when asked) in one folder, for the path picker.

    path may start with ~. Returns {path, shown, parent, exists, is_dir,
    entries: [{name, dir}]}. A path that does not exist yet returns
    exists False and the entries of its nearest existing parent's listing
    left empty, so the page can say so.
    """
    home = home or os.path.expanduser("~")
    raw = (path or "~").strip() or "~"
    full = os.path.abspath(home + raw[1:] if raw == "~" or raw.startswith("~/") else raw)
    shown = "~" + full[len(home):] if full == home or full.startswith(home + os.sep) else full
    out = {"path": full, "shown": shown, "parent": os.path.dirname(full) if full != os.sep else None,
           "exists": os.path.exists(full), "is_dir": os.path.isdir(full), "entries": []}
    if out["parent"] is not None:
        par = out["parent"]
        out["parent_shown"] = "~" + par[len(home):] if par == home or par.startswith(home + os.sep) else par
    if not out["is_dir"]:
        return out
    try:
        names = sorted(os.listdir(full), key=str.lower)
    except OSError:
        out["unreadable"] = True
        return out
    for n in names:
        if n.startswith(".") and not hidden:
            continue
        is_dir = os.path.isdir(os.path.join(full, n))
        if is_dir or files:
            out["entries"].append({"name": n, "dir": is_dir})
    out["entries"].sort(key=lambda e: (not e["dir"], e["name"].lower()))
    return out


# The server answers on several threads; a save reads, changes and replaces a
# whole file, so two saves at once must take turns or one is lost.
SAVE_LOCK = threading.Lock()


def apply(account, plugin_dirs, key, plugin_ids, value, reset=False, storage_factory=Storage):
    """Save one setting for every plugin named that declares it.

    value None with reset=True removes the saved value (back to the default),
    or the stored secret. Returns the ids written. Raises ValueError for a
    value the setting does not accept, KeyError for an unknown key or plugin.
    """
    plugins = {p["id"]: p for p in plugins_for(account, plugin_dirs)}
    targets = []
    for pid in plugin_ids:
        p = plugins.get(pid)
        if p is None or key not in p["config"]:
            raise KeyError(f"{pid} declares no setting {key}")
        problem = spec_problem(p["config"][key])
        if problem:
            raise ValueError(f"{key} of {pid} cannot be saved: {problem}")
        targets.append((pid, p["config"][key]))
    if not targets:
        raise KeyError("no plugin named")
    with SAVE_LOCK:
        write_targets(account, key, targets, value, reset, storage_factory)
    return [pid for pid, _ in targets]


def write_targets(account, key, targets, value, reset, storage_factory):
    for pid, spec in targets:
        if spec.get("sensitive"):
            if not reset:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError("a secret needs a value")
                value = value.strip()
            for folder in account["folders"]:
                storage_factory(folder).set(pid, key, None if reset else value)
        else:
            saved = None if reset else coerce(spec, value)
            save_option(account["settings"], pid, key, saved)
