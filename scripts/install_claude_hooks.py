#!/usr/bin/env python3
"""Add or remove the Busy Beaver hooks in Claude Code's user settings (~/.claude/settings.json).

    python3 scripts/install_claude_hooks.py             add the hooks (keeps a backup of the file)
    python3 scripts/install_claude_hooks.py --no-approvals   add them, but permission requests stay on the Mac
    python3 scripts/install_claude_hooks.py --no-answers     add them, but a question is never answered from the beaver
    python3 scripts/install_claude_hooks.py --remove    take them out again
    python3 scripts/install_claude_hooks.py --dry-run   print only the hook changes, write nothing

Only entries whose command is one of this folder's hook scripts are touched.
Permission requests go to claude_permission_hook.sh, which waits for your yes or no on the beaver (about 35 s, then
Claude Code shows its normal dialog). A turn that ends on a question goes to claude_stop_hook.sh, which waits up to
75 s for your answer on the beaver. Both are installed by default (Dec 17) and print nothing when the service is not
running, so Claude Code then behaves as it does without them. BEAVER_APPROVALS=false turns approvals off in the service.
"""
import argparse
import json
import os
import shlex
import shutil
from pathlib import Path

# SubagentStop and PostToolUseFailure end a helper's wait (Dec 10): without them a helper's approved command that
# failed, or a helper that ended, left its chat on "needs you" for good.
EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "PermissionRequest", "Notification",
          "Stop", "SubagentStop", "SessionEnd")
TOOL_EVENTS = ("PostToolUse", "PostToolUseFailure", "PermissionRequest")
# Quoted, because Claude Code runs the command through a shell: a folder name with spaces must stay one path.
HOOK = shlex.quote(str(Path(__file__).resolve().parent / "claude_hook.sh"))
ASK = shlex.quote(str(Path(__file__).resolve().parent / "claude_permission_hook.sh"))
ANSWER = shlex.quote(str(Path(__file__).resolve().parent / "claude_stop_hook.sh"))
REWAKE = shlex.quote(str(Path(__file__).resolve().parent / "claude_rewake_hook.sh"))
OURS = {HOOK, ASK, ANSWER, REWAKE}


def without_ours(groups: list) -> list:
    kept = []
    for group in groups:
        hooks = [h for h in group.get("hooks", []) if h.get("command") not in OURS]
        if hooks:
            kept.append({**group, "hooks": hooks})
    return kept


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-approvals", action="store_true", help="permission requests stay on the Mac")
    parser.add_argument("--no-answers", action="store_true",
                        help="a turn that ends on a question does not wait for your answer on the beaver")
    # Both were opt-in before Dec 17. The old flags are still accepted, so an earlier command keeps working.
    parser.add_argument("--approvals", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--answers", action="store_true", help=argparse.SUPPRESS)
    config_dir = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    parser.add_argument("--settings", type=Path, default=config_dir / "settings.json")
    args = parser.parse_args()
    approvals, answers = not args.no_approvals, not args.no_answers

    if args.remove and not args.dry_run and not args.settings.exists():
        print("Nothing to remove.")
        return
    settings = json.loads(args.settings.read_text(encoding="utf-8")) if args.settings.exists() else {}
    hooks = settings.get("hooks") or {}
    changes = {}
    for event in EVENTS:
        old = hooks.get(event, [])
        groups = without_ours(old)
        after = []
        if not args.remove:
            # async: the hook runs in the background, so it can never slow a session down.
            group = {"hooks": [{"type": "command", "command": HOOK, "timeout": 5, "async": True}]}
            if event == "PermissionRequest" and approvals:
                # Not async: Claude Code reads this hook's answer. The timeout is above the server's wait.
                group = {"hooks": [{"type": "command", "command": ASK, "timeout": 120}]}
            if event == "Stop" and answers:
                # Not async: Claude Code reads this hook's answer and goes on with your words. Above the lab's wait.
                group = {"hooks": [{"type": "command", "command": ANSWER, "timeout": 90}]}
            if event in TOOL_EVENTS:
                group = {"matcher": "*", **group}
            groups.append(group)
            after = group["hooks"]
        if args.dry_run:
            before = [h for g in old for h in g.get("hooks", []) if h.get("command") in OURS]
            if before != after:
                changes[event] = {"remove": before, "add": after}
            continue
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if args.dry_run:
        print(json.dumps(changes, indent=2))
        return
    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)

    text = json.dumps(settings, indent=2) + "\n"
    if args.settings.exists():
        shutil.copy2(args.settings, args.settings.with_name(args.settings.name + ".bak-beaver"))
    args.settings.parent.mkdir(parents=True, exist_ok=True)
    args.settings.write_text(text, encoding="utf-8")
    mode = " (the beaver can answer permission requests)" if approvals and not args.remove else ""
    print(("Removed" if args.remove else "Installed") + f" Busy Beaver hooks in {args.settings}{mode}")


if __name__ == "__main__":
    main()
