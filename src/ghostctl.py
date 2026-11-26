#!/usr/bin/env python3
"""
ghostctl.py — press a key, tell Ghost what to do.

    python3 src/ghostctl.py ask "почему реплики, а не шардинг"
    python3 src/ghostctl.py            # ask the last thing you heard
    python3 src/ghostctl.py snap       # take one screenshot now
    python3 src/ghostctl.py hide       # hide / show the overlay
    python3 src/ghostctl.py mode manual
    python3 src/ghostctl.py status

Exit code 0 when Ghost accepted the command, 1 otherwise (nothing listening,
bad command). Bind it to a desktop global shortcut on Wayland, where an X11
client cannot grab keys itself.
"""

import argparse
import json
import sys

if __package__ in (None, ""):
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))

from control import send_command  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="ghostctl", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--socket", help="path of the Ghost control socket")
    parser.add_argument("command", nargs="?", default="ask",
                        help="ask | snap | hide | mode | status (default: ask)")
    parser.add_argument("argument", nargs="*", help="text for ask, or auto|manual for mode")
    args = parser.parse_args(argv)

    command = args.command.lower()
    argument = " ".join(args.argument) if args.argument else None
    if command == "mode" and argument not in ("auto", "manual"):
        print("mode takes auto or manual", file=sys.stderr)
        return 1
    if argument is not None and command not in ("ask", "mode"):
        print(f"{command} takes no argument", file=sys.stderr)
        return 1

    reply = send_command({"cmd": command, "arg": argument}, path=args.socket)
    print(json.dumps(reply, ensure_ascii=False))
    return 0 if reply.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
