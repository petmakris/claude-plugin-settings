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
import os
import re
import subprocess
import sys
import tempfile
import unicodedata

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
    return read_json(os.path.join(root, ".claude-plugin", "plugin.json"), {}) or {}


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
    man = manifest(root)
    name = man.get("name") or os.path.basename(root)
    config = man.get("userConfig") or {}
    if not isinstance(config, dict):
        config = {}
    bridge = read_json(os.path.join(root, "hooks", "settings-env.json"), {}) or {}
    return {
        "id": plugin_id or name + "@inline",
        "name": name,
        "root": root,
        "enabled": enabled,
        "config": {k: v for k, v in config.items() if isinstance(v, dict)},
        "users": key_users(root, man),
        "variables": bridge if isinstance(bridge, dict) else {},
    }


def installed_plugins(account, settings):
    """Plugins installed through /plugin in any folder of the account group."""
    enabled = (settings.get("enabledPlugins") or {}) if isinstance(settings, dict) else {}
    found = {}
    for folder in account["folders"]:
        data = read_json(os.path.join(folder, "plugins", "installed_plugins.json"), {}) or {}
        for pid, entries in (data.get("plugins") or {}).items():
            if pid in found or not isinstance(entries, list):
                continue
            entries = sorted(entries, key=lambda e: e.get("scope") != "user")
            for e in entries:
                path = e.get("installPath")
                if isinstance(path, str) and os.path.isdir(path):
                    found[pid] = path
                    break
    return [load_plugin(path, pid, bool(enabled.get(pid))) for pid, path in sorted(found.items())]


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


class Storage:
    """Read and write pluginSecrets for one account folder."""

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
        """The whole credentials object, {} if there is none, None if unreadable."""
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
        entry = (data.get("pluginSecrets") or {}).get(plugin_id) or {}
        return set(entry) if isinstance(entry, dict) else set()

    def set(self, plugin_id, key, value):
        """Store a secret, or remove it when value is None."""
        data = self.read()
        if data is None:
            raise OSError("cannot read " + self.where())
        secrets = data.get("pluginSecrets") or {}
        entry = secrets.get(plugin_id) or {}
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


def save_option(settings_path, plugin_id, key, value):
    """Save pluginConfigs.<id>.options.<key>, or remove it when value is None."""
    real = os.path.realpath(settings_path)
    if os.path.exists(real):
        with open(real, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(settings_path + " does not hold a JSON object")
    else:
        data = {}
    configs = data.get("pluginConfigs") or {}
    entry = configs.get(plugin_id) or {}
    options = entry.get("options") or {}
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
    write_file(real, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def saved_options(settings, plugin_id):
    configs = (settings.get("pluginConfigs") or {}) if isinstance(settings, dict) else {}
    return ((configs.get(plugin_id) or {}).get("options")) or {}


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
        except (TypeError, ValueError):
            raise ValueError(f"{value!r} is not a number")
        value = int(number) if number.is_integer() else number
    elif spec.get("multiple"):
        if not isinstance(value, list):
            raise ValueError("expected a list")
    elif not isinstance(value, str):
        raise ValueError(f"{value!r} is not text")
    faults = check_settings.value_faults(spec, value)
    if faults:
        raise ValueError("; ".join(faults))
    return value


def state(account, plugin_dirs=(), storage_factory=Storage):
    """Everything the page shows for one account group."""
    settings = read_json(account["settings"], {}) or {}
    plugins = plugins_for(account, plugin_dirs)
    keys = {}
    for p in plugins:
        saved = saved_options(settings, p["id"])
        stored = None
        if any(s.get("sensitive") for s in p["config"].values()):
            stored = storage_factory(account["folders"][0]).stored(p["id"])
        for key, spec in p["config"].items():
            k = keys.setdefault(key, {"key": key, "spec": spec, "plugins": [], "users": set(),
                                      "variables": set(), "saved": {}, "stored": {}})
            k["plugins"].append(p["id"])
            k["users"].update(p["users"].get(key, []))
            if p["variables"].get(key):
                k["variables"].add(p["variables"][key])
            if key in saved:
                k["saved"][p["id"]] = saved[key]
            if spec.get("sensitive"):
                k["stored"][p["id"]] = None if stored is None else key in stored
    rows = []
    for k in keys.values():
        spec = k["spec"]
        default = spec.get("default")
        value = next((k["saved"][pid] for pid in k["plugins"] if pid in k["saved"]), None)
        has_saved = bool(k["saved"])
        row = {
            "key": k["key"],
            "title": spec.get("title") or k["key"],
            "description": spec.get("description") or "",
            "type": spec.get("type", "string"),
            "options": spec.get("options"),
            "multiple": bool(spec.get("multiple")),
            "min": spec.get("min"),
            "max": spec.get("max"),
            "sensitive": bool(spec.get("sensitive")),
            "required": bool(spec.get("required")),
            "default": default,
            "plugins": k["plugins"],
            "users": sorted(k["users"]),
            "variables": sorted(k["variables"]),
        }
        if row["sensitive"]:
            flags = list(k["stored"].values())
            row["stored"] = None if None in flags else any(flags)
            row["changed"] = bool(row["stored"])
        else:
            row["value"] = value if has_saved else default
            row["saved"] = has_saved
            row["changed"] = has_saved and value != default
            row["differs"] = len({json.dumps(v, sort_keys=True) for v in k["saved"].values()}) > 1 or (
                has_saved and len(k["saved"]) < len(k["plugins"]) and value != default)
        rows.append(row)
    pages = make_pages(plugins, rows)
    return {
        "account": {k: account[k] for k in ("id", "names", "folders", "settings")},
        "secrets": storage_factory(account["folders"][0]).where(),
        "plugins": [{"id": p["id"], "name": p["name"], "root": p["root"], "enabled": p["enabled"],
                     "keys": list(p["config"])} for p in plugins],
        "rows": rows,
        "pages": pages,
    }


def make_pages(plugins, rows):
    """Group the settings into pages for the menu.

    A key several plugins declare goes on the shared page. Otherwise a key
    goes on the page of the one skill that uses it, and keys no skill or
    several skills use go on the plugin's "Other settings" page.
    """
    by_key = {r["key"]: r for r in rows}
    pages = []
    shared = [r["key"] for r in rows if len(r["plugins"]) > 1]
    if shared:
        pages.append({"id": "shared", "group": "Used by several plugins", "title": "Shared",
                      "keys": shared})
    for p in plugins:
        own = [k for k in p["config"] if len(by_key[k]["plugins"]) == 1]
        per_skill, other = {}, []
        for k in own:
            users = p["users"].get(k, [])
            if len(users) == 1:
                per_skill.setdefault(users[0], []).append(k)
            else:
                other.append(k)
        for skill in sorted(per_skill):
            pages.append({"id": p["id"] + "/" + skill, "group": p["id"], "title": skill,
                          "keys": per_skill[skill]})
        if other:
            pages.append({"id": p["id"] + "/", "group": p["id"], "title": "Other settings",
                          "keys": other})
    return pages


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
        targets.append((pid, p["config"][key]))
    if not targets:
        raise KeyError("no plugin named")
    for pid, spec in targets:
        if spec.get("sensitive"):
            if not reset and (not isinstance(value, str) or value == ""):
                raise ValueError("a secret needs a value")
            for folder in account["folders"]:
                storage_factory(folder).set(pid, key, None if reset else value)
        else:
            saved = None if reset else coerce(spec, value)
            save_option(account["settings"], pid, key, saved)
    return [pid for pid, _ in targets]
