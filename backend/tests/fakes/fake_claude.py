"""A stand-in for `claude -p --output-format stream-json`, for the lab's runner tests. It never calls a model.

It replays the sanitized fixture in tests/fixtures/claude_t2.jsonl (Claude Code 2.1.257), with the init event rewritten
to what this command line asked for, the way the real CLI reports it. FAKE_VARIANT picks a case, and FAKE_LOG gets
one JSON line about how it was started (argv, env, folder, stdin, process group).

Variants:
- ok: init, rate limits, three tool calls, then the recorded answer and result
- bash / mcp / wrong_cwd / haiku / plan: an init the launch check must refuse; it would work 2 s later if not killed
- max_turns: the recorded error_max_turns result (tests/fixtures/claude_t7_max_turns.json), exit 1
- hang: ignores SIGINT, starts a child process and never ends
- leaves_child: finishes normally but leaves a child process running

For the lab's task checks, with any variant that answers: FAKE_ANSWER replaces the recorded answer, FAKE_WRITE names a
file it writes in its folder first (as a fix would), and FAKE_PAUSE is seconds to wait after the tool calls.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
MODELS = {"sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5-20251001"}


def flag(name: str) -> str | None:
    args = sys.argv[1:]
    return args[args.index(name) + 1] if name in args else None


def note(entry: dict) -> None:
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps(entry) + "\n")


def emit(event: dict) -> None:
    print(json.dumps(event), flush=True)


def tool_use(session: str, name: str, **args: str) -> dict:
    return {"type": "assistant", "session_id": session, "message": {
        "model": "claude-sonnet-5", "role": "assistant",
        "content": [{"type": "tool_use", "id": f"toolu_fake_{name}", "name": name, "input": args}]}}


def main() -> int:
    variant = os.environ.get("FAKE_VARIANT", "ok")
    devnull, stdin = os.stat(os.devnull), os.fstat(0)
    note({"argv": sys.argv[1:], "cwd": os.getcwd(), "pgid_is_pid": os.getpgid(0) == os.getpid(),
          "stdin_devnull": (stdin.st_dev, stdin.st_ino) == (devnull.st_dev, devnull.st_ino),
          "env": {k: v for k, v in os.environ.items() if not k.startswith("FAKE_")}})
    init, rate, answer, result = (json.loads(line) for line in (FIXTURES / "claude_t2.jsonl").read_text().splitlines())
    session = flag("--session-id") or flag("--resume")
    for event in (init, rate, answer, result):
        event["session_id"] = session
    init.update(cwd=os.getcwd(), tools=sorted(flag("--tools").split(",")), permissionMode=flag("--permission-mode"),
                model=MODELS.get(flag("--model"), flag("--model")))
    if variant == "bash":
        init["tools"] = sorted([*init["tools"], "Bash"])
    elif variant == "mcp":
        init["mcp_servers"] = [{"name": "beehiiv", "status": "connected"}]
    elif variant == "wrong_cwd":
        init["cwd"] = "/"
    elif variant == "haiku":
        init["model"] = MODELS["haiku"]
    elif variant == "plan":
        init["permissionMode"] = "plan"

    if variant == "hang":
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        child = subprocess.Popen(["/bin/sleep", "600"])
        note({"child": child.pid})
    emit(init)
    if variant in ("bash", "mcp", "wrong_cwd", "haiku", "plan"):
        time.sleep(2)
        note({"worked": True})
        emit(tool_use(session, "Read", file_path=f"{os.getcwd()}/.env"))
        return 0
    if variant == "hang":
        time.sleep(600)
        return 0
    emit(rate)
    emit(tool_use(session, "Read", file_path=f"{os.getcwd()}/app/newsletter_builder/builder.py"))
    emit(tool_use(session, "Grep", pattern="newsletter"))
    emit(tool_use(session, "Glob", pattern="**/*.py"))
    if variant == "max_turns":
        emit(json.loads((FIXTURES / "claude_t7_max_turns.json").read_text()) | {"session_id": session})
        return 1
    if variant == "leaves_child":
        child = subprocess.Popen(["/bin/sleep", "600"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        note({"child": child.pid})
    time.sleep(float(os.environ.get("FAKE_PAUSE") or 0))
    if os.environ.get("FAKE_WRITE"):
        Path(os.environ["FAKE_WRITE"]).write_text("changed by the fake claude\n")
    if os.environ.get("FAKE_ANSWER"):
        answer["message"]["content"] = [{"type": "text", "text": os.environ["FAKE_ANSWER"]}]
        result["result"] = os.environ["FAKE_ANSWER"]
    emit(answer)
    emit(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
