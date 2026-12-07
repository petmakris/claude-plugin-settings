"""claude-plugin-settings: see and change Claude Code plugin settings.

  claude-plugin-settings [--port N] [--host H] [--plugin-dir DIR ...] [--allow-host NAME ...]
      Serve the settings page.
  claude-plugin-settings check PLUGIN_DIR [--settings FILE] [--id ID] [--credentials FILE] [--json]
      Check one plugin's settings on this computer.
"""
import argparse
import os
import sys

from . import __version__, check_settings, server

ENV_DIRS = "CLAUDE_PLUGIN_SETTINGS_DIRS"


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "check":
        return check_settings.main(argv[1:])
    parser = argparse.ArgumentParser(
        prog="claude-plugin-settings",
        description="Serve a page that shows and changes the settings (userConfig) of every "
                    "Claude Code plugin each account on this computer has. "
                    "`claude-plugin-settings check PLUGIN_DIR` checks one plugin instead.")
    parser.add_argument("--port", type=int, default=None,
                        help="port to listen on (default $CLAUDE_PLUGIN_SETTINGS_PORT, else 8765)")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    parser.add_argument("--plugin-dir", action="append", default=[], metavar="DIR",
                        help="a plugin folder loaded with `claude --plugin-dir`; repeat for more. "
                             f"Also read from ${ENV_DIRS}, separated by '{os.pathsep}'.")
    parser.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                        help="one more name the page may be opened as, such as a proxy's "
                             "settings.example.com; repeat for more. The page always answers as "
                             "localhost, 127.0.0.1 and this computer's name, and refuses any other.")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    if args.port is None:
        env_port = os.environ.get("CLAUDE_PLUGIN_SETTINGS_PORT") or "8765"
        try:
            args.port = int(env_port)
        except ValueError:
            parser.error(f"CLAUDE_PLUGIN_SETTINGS_PORT={env_port!r} is not a port number")
    dirs = [d for d in os.environ.get(ENV_DIRS, "").split(os.pathsep) if d] + args.plugin_dir
    for d in dirs:
        if not os.path.isdir(os.path.expanduser(d)):
            # The page lists it too, under "No settings", with the same reason.
            print(f"claude-plugin-settings: {d} is not a folder, so it has no plugin", file=sys.stderr)
    return server.serve(args.host, args.port, dirs, allow_hosts=args.allow_host)


if __name__ == "__main__":
    sys.exit(main())
