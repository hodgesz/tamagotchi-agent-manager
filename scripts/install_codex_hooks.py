#!/usr/bin/env python3
"""Add (or remove) the Busy Beaver Stop hook to Codex, in ~/.codex/hooks.json (Codex's hooks, the same format as
Claude Code's). When a Codex turn ends on a question, the beaver shows Yes / No / Other and your answer goes back to
the same conversation.

    python3 scripts/install_codex_hooks.py            add it (keeps a backup of the file)
    python3 scripts/install_codex_hooks.py --remove   take it out again
    python3 scripts/install_codex_hooks.py --dry-run  print only the hook changes, write nothing
"""
from __future__ import annotations

import argparse
import json
import shutil
import time
from pathlib import Path

FILE = Path.home() / ".codex" / "hooks.json"
COMMAND = str(Path(__file__).resolve().parent / "codex_stop_hook.sh")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    data = json.loads(FILE.read_text()) if FILE.exists() else {}
    hooks = data.setdefault("hooks", {})
    stop, before = [], []
    for group in hooks.get("Stop", []):
        # Dec 15: another hook may share our group. Keep it out of both the removal and the preview.
        if not isinstance(group, dict):
            continue
        kept = []
        for hook in group.get("hooks", []):
            if isinstance(hook, dict) and hook.get("command") == COMMAND:
                before.append(hook)
            else:
                kept.append(hook)
        if kept:
            stop.append({**group, "hooks": kept})
    after = [] if args.remove else [{"type": "command", "command": COMMAND, "timeout": 90}]
    if args.dry_run:
        changes = {"Stop": {"remove": before, "add": after}} if before != after else {}
        print(json.dumps(changes, indent=2))
        return
    if not args.remove:
        # Not async: Codex reads this hook's answer. The timeout is above the lab's 75 s wait.
        stop.append({"hooks": after})
    if stop:
        hooks["Stop"] = stop
    else:
        hooks.pop("Stop", None)
    text = json.dumps(data, indent=2) + "\n"
    if FILE.exists():
        shutil.copy2(FILE, FILE.with_name(f"hooks.json.bak-{time.strftime('%Y%m%d-%H%M%S')}"))
    FILE.write_text(text)
    print("Removed the Busy Beaver hook from Codex." if args.remove else
          f"Installed the Busy Beaver Stop hook in {FILE}. New Codex conversations pick it up.")


if __name__ == "__main__":
    main()
