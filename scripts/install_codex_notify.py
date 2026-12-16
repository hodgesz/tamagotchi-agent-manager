#!/usr/bin/env python3
"""Add Busy Beaver to Codex's `notify` command (~/.codex/config.toml), or take it out again.

    python3 scripts/install_codex_notify.py            install (keeps a backup of config.toml)
    python3 scripts/install_codex_notify.py --remove   restore the notify line as it was
    python3 scripts/install_codex_notify.py --dry-run  print the new notify line, write nothing

Existing commands keep their arguments. Computer Use runs Busy Beaver through its own --previous-notify option.
Only the top-level `notify = [...]` line is changed.
"""
import argparse
import json
import os
import re
import shutil
import tomllib
from pathlib import Path

WRAPPER = str(Path(__file__).resolve().parent / "codex_notify.sh")
LINE = re.compile(r"^notify\s*=.*$", re.M)
TABLE = re.compile(r"^\s*\[", re.M)
PREVIOUS = "--previous-notify"


def computer_use(command: list[str]) -> bool:
    return len(command) >= 2 and "Codex Computer Use.app" in command[0] and command[1] == "turn-ended"


def previous_notify(command: list[str]) -> list[str] | None:
    if not computer_use(command):
        return None
    if len(command) == 2:
        return []
    if len(command) == 4 and command[2] == PREVIOUS:
        try:
            previous = json.loads(command[3])
        except ValueError:
            return None
        if isinstance(previous, list) and all(isinstance(arg, str) for arg in previous):
            return previous
    return None


def chain(command: list[str], previous: list[str]) -> list[str]:
    return [*command[:2], PREVIOUS, json.dumps(previous, separators=(",", ":"))] if previous else command[:2]


def without_beaver(command: list[str]) -> list[str]:
    while command and command[0] == WRAPPER:
        command = command[1:]
    previous = previous_notify(command)
    if not previous:
        return command
    restored = without_beaver(previous)
    if restored == previous:
        return command
    # A Computer Use repair of an older Beaver install can enclose a second copy of the client.
    if restored[:2] == command[:2] and previous_notify(restored) is not None:
        return restored
    return chain(command, restored)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    codex_home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").expanduser()
    parser.add_argument("--config", type=Path, default=codex_home / "config.toml")
    args = parser.parse_args()

    text = args.config.read_text(encoding="utf-8") if args.config.exists() else ""
    current = tomllib.loads(text).get("notify") or []
    original = without_beaver(current)
    previous = previous_notify(original)
    if args.remove:
        new = original
    elif previous is not None:
        new = chain(original, [WRAPPER, *previous])
    else:
        new = [WRAPPER, *original]

    first_table = TABLE.search(text)
    top = text[: first_table.start()] if first_table else text
    line = f"notify = {json.dumps(new, ensure_ascii=False)}" if new else ""
    if LINE.search(top):
        top = LINE.sub(lambda _: line, top, count=1)
    elif line:
        top = f"{line}\n{top}"
    result = top + (text[first_table.start():] if first_table else "")
    if tomllib.loads(result).get("notify", []) != new:
        raise SystemExit("Could not place the notify line safely; config.toml left as it was.")

    if args.dry_run:
        print(line or "(no notify line)")
        return
    if current == new:
        print("Nothing to change.")
        return
    if args.config.exists():
        shutil.copy2(args.config, args.config.with_name(args.config.name + ".bak-beaver"))
    args.config.parent.mkdir(parents=True, exist_ok=True)
    args.config.write_text(result, encoding="utf-8")
    print(("Removed the beaver from" if args.remove else "Installed the beaver in") + f" Codex notify ({args.config})")


if __name__ == "__main__":
    main()
