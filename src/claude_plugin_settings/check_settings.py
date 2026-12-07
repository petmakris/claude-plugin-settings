#!/usr/bin/env python3
"""Check a Claude Code plugin's settings (its userConfig) on this computer.

Usage: check_settings.py PLUGIN_DIR [--settings FILE] [--id PLUGIN_ID]
                         [--credentials FILE] [--json]

For each setting the plugin declares in .claude-plugin/plugin.json it prints
the value in use and where it came from:

  default   nothing is saved, the plugin's default applies
  saved     pluginConfigs.<id>.options.<key> in the account's settings.json
  variable  the variable the settings bridge maps the key to is set, and wins

It flags a wrong type, a value outside `options` or `min`/`max`, a directory
or file that does not exist, a required key with no value, and a saved value
that a set variable overrides. For a sensitive key it only says whether a
value is stored. It exits 0 when all is well, 1 when it finds a fault, and
2 when it cannot run the check (no such plugin, an unreadable file).

The account is $CLAUDE_CONFIG_DIR, else ~/.claude. The bridge's map is
hooks/settings-env.json in the plugin, if there is one.

The plugin id is the plugin's name and where it came from: `<name>@inline`
for a plugin loaded with --plugin-dir, `<name>@<marketplace>` for an
installed one. Without --id the check uses `<name>@inline` if anything is
saved under it, else the one `<name>@...` entry it finds.

This file stands alone: Python 3.9 standard library only. Plugins copy it
unchanged from the env repo's claude/plugin-settings/.
"""
import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import unicodedata

TYPES = ("string", "number", "boolean", "directory", "file")


def account_dir(environ):
    d = environ.get("CLAUDE_CONFIG_DIR")
    return d if d else os.path.join(os.path.expanduser("~"), ".claude")


def read_json(path):
    """The JSON in path. A file that is not JSON raises ValueError naming it."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        return json.loads(text)
    except ValueError as e:
        raise ValueError(f"{path} is not valid JSON ({e})")


def read_object(path, what, missing=None):
    """The JSON object in path; missing (when not None) if there is no file."""
    try:
        data = read_json(path)
    except FileNotFoundError:
        if missing is None:
            raise ValueError(f"{path} does not exist ({what})")
        return missing
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not hold a JSON object ({what})")
    return data


def object_at(data, path, where):
    """data[path[0]][path[1]]..., each an object, or {} when absent."""
    for key in path:
        data = data.get(key)
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"{key} in {where} is not an object")
    return data


def pick_id(name, configs, wanted=None):
    """The pluginConfigs key that holds this plugin's saved values."""
    if wanted:
        return wanted
    inline = name + "@inline"
    if inline in configs:
        return inline
    found = sorted(k for k in configs if k.startswith(name + "@"))
    return found[0] if found else inline


def stored_secrets(plugin_id, environ, credentials=None):
    """Names of the sensitive keys stored for this plugin, or None if unknown."""
    return read_secrets(plugin_id, environ, credentials)[0]


def read_secrets(plugin_id, environ, credentials=None):
    """The names of this plugin's stored sensitive keys (None if unknown), and a note ("" if none).

    Claude Code keeps them under pluginSecrets.<id> in its secure storage:
    the file .credentials.json in the account folder on Linux, the login
    keychain on macOS. The note says why the answer is unknown, or that a
    credentials file named with --credentials does not exist.
    """
    if credentials or sys.platform != "darwin":
        path = credentials or os.path.join(
            environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR") or account_dir(environ),
            ".credentials.json")
        try:
            data = read_json(path)
        except FileNotFoundError:
            return set(), (f"{path} does not exist, so no value is stored" if credentials else "")
        except IsADirectoryError:
            return None, f"cannot read the secure storage: {path} is a folder, not a file"
        except OSError as e:
            return None, f"cannot read the secure storage: {path}: {e.strerror or e}"
        except ValueError as e:
            return None, f"cannot read the secure storage: {e}"
    else:
        path = "the macOS keychain"
        data = keychain_credentials(environ)
        if data is None:
            return None, "cannot read the secure storage in the macOS keychain"
    if not isinstance(data, dict):
        return None, f"cannot read the secure storage: {path} does not hold a JSON object"
    secrets = data.get("pluginSecrets")
    secrets = {} if secrets is None else secrets
    if not isinstance(secrets, dict):
        return None, f"cannot read the secure storage: pluginSecrets in {path} is not an object"
    entry = secrets.get(plugin_id)
    entry = {} if entry is None else entry
    if not isinstance(entry, dict):
        return None, f"cannot read the secure storage: pluginSecrets.{plugin_id} in {path} is not an object"
    return set(entry), ""


def keychain_credentials(environ):
    """Claude Code's credentials item in the macOS keychain, as JSON."""
    secure = environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR")
    default = (not secure) if secure is not None else not environ.get("CLAUDE_CONFIG_DIR")
    service = "Claude Code-credentials"
    if not default:
        folder = unicodedata.normalize("NFC", secure if secure is not None else account_dir(environ))
        service += "-" + hashlib.sha256(folder.encode()).hexdigest()[:8]
    user = environ.get("USER") or "claude-code-user"
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-a", user, "-s", service, "-w"],
            capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return {}
    try:
        return json.loads(out.stdout)
    except ValueError:
        return None


def type_fault(spec, value):
    """Why the value does not fit the setting's type, or None."""
    kind = spec.get("type", "string")
    if kind not in TYPES:
        return f"unknown type {kind!r}"
    if kind == "boolean":
        if isinstance(value, bool) or (isinstance(value, str) and value in ("true", "false")):
            return None
        return f"{value!r} is not true or false"
    if kind == "number":
        if isinstance(value, bool):
            return f"{value!r} is not a number"
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return f"{value!r} is not a number"
        # JSON has no NaN or Infinity: Claude Code drops a settings.json that holds one.
        return None if math.isfinite(number) else f"{value!r} is not a number"
    if spec.get("multiple") and isinstance(value, list):
        return None if all(isinstance(v, str) for v in value) else f"{value!r} is not a list of text"
    if not isinstance(value, str):
        return f"{value!r} is not text"
    return None


def value_faults(spec, value):
    fault = type_fault(spec, value)
    if fault:
        return [fault]
    faults = []
    kind = spec.get("type", "string")
    options = spec.get("options")
    if options:
        values = value if isinstance(value, list) else [value]
        for v in values:
            if v not in options:
                faults.append(f"{v!r} is not one of: {', '.join(map(str, options))}")
    if kind == "number":
        number = float(value)
        for edge in ("min", "max"):
            if edge in spec and (isinstance(spec[edge], bool) or not isinstance(spec[edge], (int, float))):
                faults.append(f"the plugin's {edge} {spec[edge]!r} is not a number")
        if is_number(spec.get("min")) and number < spec["min"]:
            faults.append(f"{value} is below the minimum {spec['min']}")
        if is_number(spec.get("max")) and number > spec["max"]:
            faults.append(f"{value} is above the maximum {spec['max']}")
    if kind in ("directory", "file") and value != "":
        path = os.path.expanduser(value)
        if not os.path.exists(path):
            faults.append(f"{kind} {value} does not exist")
        elif kind == "directory" and not os.path.isdir(path):
            faults.append(f"{value} is a file, not a directory")
        elif kind == "file" and not os.path.isfile(path):
            faults.append(f"{value} is a directory, not a file")
    return faults


def is_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def check(plugin_dir, environ, settings_path=None, plugin_id=None, credentials=None):
    """Return the report: the plugin id and one row per setting."""
    manifest_path = os.path.join(plugin_dir, ".claude-plugin", "plugin.json")
    if not os.path.isdir(plugin_dir):
        raise ValueError(f"{plugin_dir} is not a folder")
    manifest = read_object(manifest_path, "the plugin's manifest")
    name = manifest.get("name")
    if not isinstance(name, str) or not name:
        name = os.path.basename(os.path.abspath(plugin_dir))
    config = manifest.get("userConfig") or {}
    if not isinstance(config, dict):
        raise ValueError(f"userConfig in {manifest_path} is not an object")

    given = settings_path is not None
    settings_path = settings_path or os.path.join(account_dir(environ), "settings.json")
    if given and not os.path.exists(settings_path):
        raise ValueError(f"{settings_path} does not exist")
    if os.path.isdir(settings_path):
        raise ValueError(f"{settings_path} is a folder, not a settings file")
    missing = not os.path.exists(settings_path)
    settings = {} if missing else read_settings_file(settings_path)
    configs = object_at(settings, ["pluginConfigs"], settings_path)
    pid = pick_id(name, configs, plugin_id)
    saved = object_at(configs, [pid, "options"], settings_path)

    bridge_path = os.path.join(plugin_dir, "hooks", "settings-env.json")
    bridge = read_object(bridge_path, "the plugin's settings bridge", missing={})

    secrets, secrets_note = None, ""
    if any(isinstance(s, dict) and s.get("sensitive") for s in config.values()):
        secrets, secrets_note = read_secrets(pid, environ, credentials)

    rows = []
    for key, spec in config.items():
        row = {"key": key, "faults": [], "warnings": []}
        rows.append(row)
        if not isinstance(spec, dict):
            row["faults"].append("its declaration is not an object")
            continue
        variable = bridge.get(key)
        row["variable"] = variable
        if spec.get("sensitive"):
            row["sensitive"] = True
            row["source"] = "secure storage"
            row["stored"] = None if secrets is None else key in secrets
            if secrets_note:
                row["warnings"].append(secrets_note)
            if variable and variable in environ:
                row["source"] = "variable"
            elif spec.get("required") and row["stored"] is False and "default" not in spec:
                row["faults"].append("required, and no value is stored")
            if key in saved:
                row["warnings"].append("a sensitive value is saved in settings.json in plain text")
            continue

        if key in saved:
            value, source = saved[key], "saved"
        elif "default" in spec:
            value, source = spec["default"], "default"
        else:
            value, source = None, None
        if variable and variable in environ:
            if source == "saved" and str(saved[key]) != environ[variable]:
                row["warnings"].append(
                    f"the saved value {saved[key]!r} is overridden by {variable}={environ[variable]!r}")
            value, source = environ[variable], "variable"
        row["value"], row["source"] = value, source
        if value is None or value == "":
            if spec.get("required"):
                row["faults"].append("required, and has no value")
            continue
        row["faults"].extend(value_faults(spec, value))
    for key in saved:
        if key not in config:
            rows.append({"key": key, "source": "saved", "value": saved[key], "faults": [],
                         "warnings": ["saved, but the plugin no longer declares it"]})
    return {"plugin": name, "id": pid, "settings": settings_path, "settings_missing": missing, "rows": rows}


def read_settings_file(path):
    """settings.json as an object; an empty file holds nothing yet."""
    with open(path, encoding="utf-8") as f:
        if not f.read().strip():
            return {}
    return read_object(path, "the account's settings")


def render(report):
    lines = [f"{report['plugin']}: settings saved as pluginConfigs[\"{report['id']}\"] in {report['settings']}"]
    if report.get("settings_missing"):
        lines.append(f"  note: {report['settings']} does not exist yet, so nothing is saved")
    if not report["rows"]:
        lines.append("  declares no settings")
    for row in report["rows"]:
        if row.get("sensitive"):
            stored = {True: "a value is stored", False: "no value stored", None: "unknown"}[row["stored"]]
            shown = f"(sensitive) {stored}"
            if row["source"] == "variable":
                shown += f"; {row['variable']} is set and wins"
        else:
            value = row.get("value")
            shown = "(no value)" if value is None else json.dumps(value, ensure_ascii=False)
            shown += f"  [{row.get('source') or 'none'}]"
        lines.append(f"  {row['key']} = {shown}")
        for fault in row["faults"]:
            lines.append(f"    FAULT: {fault}")
        for warning in row["warnings"]:
            lines.append(f"    note: {warning}")
    faults = sum(len(r["faults"]) for r in report["rows"])
    lines.append("ok" if not faults else f"{faults} fault(s)")
    return "\n".join(lines)


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(description="Check a Claude Code plugin's settings.")
    parser.add_argument("plugin_dir")
    parser.add_argument("--settings", help="settings.json to read (default: the account's)")
    parser.add_argument("--id", help="the plugin id in pluginConfigs (default: found)")
    parser.add_argument("--credentials", help="credentials file holding pluginSecrets")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    try:
        report = check(args.plugin_dir, environ, args.settings, args.id, args.credentials)
    except (OSError, ValueError) as e:
        message = f"{e.filename}: {e.strerror}" if isinstance(e, OSError) and e.filename else str(e)
        if args.json:
            print(json.dumps({"error": message}, indent=2))
        print(f"check_settings: {message}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 1 if any(r["faults"] for r in report["rows"]) else 0


if __name__ == "__main__":
    sys.exit(main())
