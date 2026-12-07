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
value is stored. It exits 1 when there is a fault, 0 otherwise.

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
import os
import subprocess
import sys
import unicodedata

TYPES = ("string", "number", "boolean", "directory", "file")


def account_dir(environ):
    d = environ.get("CLAUDE_CONFIG_DIR")
    return d if d else os.path.join(os.path.expanduser("~"), ".claude")


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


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
    """Names of the sensitive keys stored for this plugin, or None if unknown.

    Claude Code keeps them under pluginSecrets.<id> in its secure storage:
    the file .credentials.json in the account folder on Linux, the login
    keychain on macOS.
    """
    data = None
    if credentials or sys.platform != "darwin":
        path = credentials or os.path.join(
            environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR") or account_dir(environ),
            ".credentials.json")
        try:
            data = read_json(path)
        except FileNotFoundError:
            return set()
        except (OSError, ValueError):
            return None
    else:
        data = keychain_credentials(environ)
        if data is None:
            return None
    secrets = (data or {}).get("pluginSecrets") or {}
    entry = secrets.get(plugin_id) or {}
    return set(entry) if isinstance(entry, dict) else set()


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
        if isinstance(value, (int, float)):
            return None
        try:
            float(value)
            return None
        except (TypeError, ValueError):
            return f"{value!r} is not a number"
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
        if "min" in spec and number < spec["min"]:
            faults.append(f"{value} is below the minimum {spec['min']}")
        if "max" in spec and number > spec["max"]:
            faults.append(f"{value} is above the maximum {spec['max']}")
    if kind in ("directory", "file") and value != "":
        path = os.path.expanduser(value)
        if kind == "directory" and not os.path.isdir(path):
            faults.append(f"directory {value} does not exist")
        if kind == "file" and not os.path.isfile(path):
            faults.append(f"file {value} does not exist")
    return faults


def check(plugin_dir, environ, settings_path=None, plugin_id=None, credentials=None):
    """Return the report: the plugin id and one row per setting."""
    manifest = read_json(os.path.join(plugin_dir, ".claude-plugin", "plugin.json"))
    name = manifest.get("name") or os.path.basename(os.path.abspath(plugin_dir))
    config = manifest.get("userConfig") or {}

    settings_path = settings_path or os.path.join(account_dir(environ), "settings.json")
    try:
        settings = read_json(settings_path)
    except FileNotFoundError:
        settings = {}
    configs = settings.get("pluginConfigs") or {}
    pid = pick_id(name, configs, plugin_id)
    saved = ((configs.get(pid) or {}).get("options")) or {}

    bridge_path = os.path.join(plugin_dir, "hooks", "settings-env.json")
    try:
        bridge = read_json(bridge_path)
    except FileNotFoundError:
        bridge = {}

    secrets = None
    if any(isinstance(s, dict) and s.get("sensitive") for s in config.values()):
        secrets = stored_secrets(pid, environ, credentials)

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
            if secrets is None:
                row["stored"] = None
                row["warnings"].append("cannot read the secure storage to see if a value is stored")
            else:
                row["stored"] = key in secrets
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
    return {"plugin": name, "id": pid, "settings": settings_path, "rows": rows}


def render(report):
    lines = [f"{report['plugin']}: settings saved as pluginConfigs[\"{report['id']}\"] in {report['settings']}"]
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
            shown = "(no value)" if value is None else json.dumps(value)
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
        print(f"check_settings: {e}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 1 if any(r["faults"] for r in report["rows"]) else 0


if __name__ == "__main__":
    sys.exit(main())
