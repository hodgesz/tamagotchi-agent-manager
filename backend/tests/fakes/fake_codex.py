"""A stand-in for `codex exec --json` and `codex exec resume --json`, for the lab's runner tests. It never calls a model.

It replays the sanitized fixtures in tests/fixtures (Codex 0.160.0) and writes the last agent message to the -o file,
as the real CLI does. FAKE_VARIANT picks a case, and FAKE_LOG gets one JSON line about how it was started.

Variants:
- run1: one command (wc -w) and the answer '5'
- run3: two commands and two messages; the answer is the last one
- writer: the recorded 'already has an active writer' error on stderr, nothing on stdout, exit 1
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def main() -> int:
    variant = os.environ.get("FAKE_VARIANT", "run1")
    args = sys.argv[1:]
    devnull, stdin = os.stat(os.devnull), os.fstat(0)
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({"argv": args, "cwd": os.getcwd(), "pgid_is_pid": os.getpgid(0) == os.getpid(),
                            "stdin_devnull": (stdin.st_dev, stdin.st_ino) == (devnull.st_dev, devnull.st_ino),
                            "env": {k: v for k, v in os.environ.items() if not k.startswith("FAKE_")}}) + "\n")
    if variant == "writer":
        sys.stderr.write((FIXTURES / "codex_run4_writer.err").read_text())
        return 1
    last = ""
    for line in (FIXTURES / f"codex_{variant}.jsonl").read_text().splitlines():
        event = json.loads(line)
        if event["type"] == "thread.started" and args[:2] == ["exec", "resume"]:
            event["thread_id"] = args[-2]
        item = event.get("item") or {}
        if event["type"] == "item.completed" and item.get("type") == "agent_message":
            last = item["text"]
        print(json.dumps(event), flush=True)
    Path(args[args.index("-o") + 1]).write_text(last)
    return 0


if __name__ == "__main__":
    sys.exit(main())
