> **This repository is archived.** The tool is maintained in another repository since 15 December 2026, and its releases come from there.

Install it from PyPI: `uv tool install claude-plugin-settings`.

---

<p align="center">
  <img src="https://raw.githubusercontent.com/petmakris/claude-plugin-settings/main/media/page.png" alt="The settings page: one plugin chosen in the plugin menu, its skills on the left, the house-style settings with backdrop swatches" width="100%">
</p>

# claude-plugin-settings

A page that shows the settings of every Claude Code plugin on this computer and changes them. It saves a change in the same place Claude Code does, so `/config` and the page always agree. It also holds a check that prints the value each setting of one plugin has and where that value comes from.

```sh
uvx claude-plugin-settings                       # the page, on http://localhost:8765/
uvx claude-plugin-settings check ./my-plugin     # the check for one plugin
```

It needs Python 3.9 or newer and nothing else.

## What a plugin setting is

A plugin declares its settings under `userConfig` in `.claude-plugin/plugin.json`. A skill uses one by writing `${user_config.KEY}`, and Claude Code puts the value in before the model reads the skill. The [plugins reference](https://code.claude.com/docs/en/plugins-reference.md#user-configuration) has the details.

```json
{
  "name": "looks",
  "userConfig": {
    "backdrop": {
      "type": "string",
      "title": "Backdrop look",
      "description": "The ground every page sits on.",
      "default": "mist",
      "options": ["mist", "haze", "frost", "snow"]
    }
  }
}
```

Claude Code saves a value in two places:

| Setting | Where it is saved |
|---|---|
| Plain | `pluginConfigs.<plugin id>.options.<key>` in the account's `settings.json` |
| `sensitive: true` | `pluginSecrets.<plugin id>.<key>` in the secure storage |

The secure storage is the login keychain on macOS and `.credentials.json` in the account folder on Linux. The page writes the same places and nothing else.

## What the page shows

- **Every account.** An account is a folder Claude Code uses as `CLAUDE_CONFIG_DIR`: `~/.claude` (shown as `default`) and every `~/.claude-*` folder. Accounts whose `settings.json` is a link to the same file share their settings, so they show together as one choice, such as `default + work`. A secret of such a group is written to the secure storage of each account in it, and the page names each place. A `settings.json` that is not valid JSON, or is read-only, is said at the top of the page before you try to save.
- **Every plugin with settings.** It finds the plugins installed with `/plugin` from each account's `plugins/installed_plugins.json`. A plugin loaded with `claude --plugin-dir DIR` is not recorded anywhere, so give the page the same folders: `--plugin-dir DIR`, or `CLAUDE_PLUGIN_SETTINGS_DIRS` with the folders separated by `:`. Such a plugin is saved as `<name>@inline`.
- **Why a plugin has no settings.** The menu lists plugins without settings apart, each with its reason when it has one: a plugin.json that is not valid, an installed plugin whose folder is gone, or a `--plugin-dir` folder that does not exist.
- **Every setting, with no change to the page.** It reads each plugin's `userConfig` each time, so a new setting shows as soon as the plugin declares it.
- **Which skills use a setting.** It searches the plugin's skills, commands and agents for `${user_config.KEY}`.
- **A Changed mark and Reset.** A setting saved with a value other than its default is marked Changed. Reset removes the saved value, so the plugin's default applies again. Picking the default, or emptying a text box and saving, does the same. A copy of the default saved some other way is marked "Saved, same as the default".
- **One plugin at a time.** A menu at the top picks the plugin; its owner, version and folder show with it. Plugins can have different owners and nothing to do with each other, so each one stands alone: a change is saved to that plugin only, even when another plugin declares a setting with the same key.
- **Skills outside a plugin.** The menu also lists the account's own skills (`<account>/skills/*/SKILL.md`). Claude Code gives settings only to plugins, so these have none; the page says so, and that moving a skill into a plugin is how it gets settings.
- **A picker for folders and files.** A setting that holds a path (type `directory` or `file`, or text whose value starts with `~/` or `/`, or a key ending in `_dir`, `_home`, `_folder` or `_path`) gets a Browse button that opens a folder picker, and a line that says whether the path exists.

The page saves only when you click Save, press Enter, or pick a choice. Text typed but not saved yet stays in its box, with a note, when you move to another page or plugin or reload the tab; Escape undoes it. A secret is never kept this way. A choice of up to four options is a row of buttons, a longer one is a menu, a list of backdrop looks is a row of swatches, and a long text is a text box. Paths, numbers and short values are shown in a monospace font. A secret is never sent to the page: it only says whether a value is stored.

The controls are [Web Awesome](https://webawesome.com) 3.15 (MIT), bundled in the package, so the page works offline and no menu is the browser's own. The ground is [backdrop](https://github.com/petmakris/backdrop), whose stylesheet is bundled too. The fonts, [Inter](https://github.com/rsms/inter) and [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono), are bundled as well, so the page never calls Google or any other site.

## Options

```text
claude-plugin-settings [--port 8765] [--host 127.0.0.1] [--plugin-dir DIR ...] [--allow-host NAME ...]
claude-plugin-settings check PLUGIN_DIR [--settings FILE] [--id ID] [--credentials FILE] [--json]
```

The page listens on `127.0.0.1` only, unless you give `--host`.

The page answers only when it is opened as `localhost`, `127.0.0.1`, this computer's name, the `--host` address or a name given with `--allow-host`. Any other name gets 403. This stops a web site that points its own name at your computer from reading or changing your settings. Behind a proxy that keeps the name the browser used, give that name: `--allow-host settings.example.com`.

| Variable | What it does |
|---|---|
| `CLAUDE_PLUGIN_SETTINGS_PORT` | the port when `--port` is not given |
| `CLAUDE_PLUGIN_SETTINGS_DIRS` | more plugin folders, separated by `:` |
| `CLAUDE_PLUGIN_SETTINGS_LOG` | when set, the server prints each request |

The page accepts a save only from itself: the request must carry a header another web site cannot send without asking first, and the server never says yes to that.

## The check

`check` prints each setting of one plugin with the value in use and where it came from: `default`, `saved`, or `variable` when the plugin's settings bridge (`hooks/settings-env.json`) maps the key to a variable that is set. It flags a wrong type, a value outside `options`, `min` or `max`, a folder or file that does not exist, and a required key with no value. It exits 0 when all is well, 1 when it finds a fault, and 2 when it cannot run the check, such as for a folder that holds no plugin or a file that cannot be read.

```text
$ uvx claude-plugin-settings check ./looks
looks: settings saved as pluginConfigs["looks@inline"] in /home/me/.claude/settings.json
  backdrop = "frost"  [saved]
ok
```

`check_settings.py` is one file with no imports beyond the standard library, so a plugin can carry its own copy for its doctor and get the same answer.

## Tests

```sh
uv run python -m unittest
```

The tests work on temporary folders. The tests of the page's script need `node`, and skip without it. They never write a real `settings.json` or the keychain.

## License

MIT. The bundled Web Awesome is MIT too (`static/wa/LICENSE.md`). The bundled fonts Inter and JetBrains Mono are under the SIL Open Font License 1.1 (`static/fonts/OFL-Inter.txt`, `static/fonts/OFL-JetBrainsMono.txt`).
