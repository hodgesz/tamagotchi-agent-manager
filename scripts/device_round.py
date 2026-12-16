"""A test round on the real beaver: three made-up Claude Code chats sent to the running lab, so the device shows each
state without anyone starting real agents. Nothing is sent to a real chat, and the rows are removed at the end.

    <python with httpx> scripts/device_round.py passive    rows, one finishes, two finish together (no touch needed)
    <python with httpx> scripts/device_round.py ask        one yes/no question, then two at once (touch the answers)
    <python with httpx> scripts/device_round.py clear      remove the test rows

Run scripts/serial_log.py beside it to record what the firmware did with each touch.
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx

LAB = Path(__file__).resolve().parents[1]
SECRET = next((line.split("=", 1)[1].strip() for line in (LAB / "backend" / ".env").read_text().splitlines()
               if line.startswith("BEAVER_SECRET=")), "")
BASE = f"http://127.0.0.1:{os.getenv('WATCH_PORT', '8788')}"
CHATS = {"test-0000-a": "test-checkout", "test-0000-b": "test-billing", "test-0000-c": "test-docs",
         "test-0000-d": "test-search-and-ranking-for-the-new-marketplace", "test-0000-e": "test-mobile"}


def note(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')}  {text}", flush=True)


async def main(mode: str) -> None:
    async with httpx.AsyncClient(base_url=BASE, timeout=120, headers={"X-Beaver-Token": SECRET}) as http:
        def payload(sid: str, event: str, **extra) -> dict:
            return {"session_id": sid, "cwd": f"/Users/me/code/{CHATS[sid]}", "hook_event_name": event, **extra}

        async def event(sid: str, name: str, **extra) -> None:
            (await http.post("/hook/claude", json=payload(sid, name, **extra))).raise_for_status()

        async def ask(sid: str, question: str, tries: int = 6) -> str:
            """The blocking Stop hook, asked again while nobody answers (each wait is about 75 s)."""
            for _ in range(tries):
                await event(sid, "UserPromptSubmit")
                reply = await http.post("/hook/claude/stop", json=payload(sid, "Stop", last_assistant_message=question))
                if reply.content:
                    return json.loads(reply.content).get("reason", "")
            return "(no answer)"

        a, b, c, *_ = CHATS
        if mode == "clear":
            for sid in CHATS:
                await event(sid, "SessionEnd")
            note("test rows removed")
            return
        if mode == "passive":
            for sid in CHATS:
                await event(sid, "UserPromptSubmit")
            note("five test chats are working: five one-line rows with spinners")
            await asyncio.sleep(8)
            await http.post("/hook/claude/stop", json=payload(a, "Stop", last_assistant_message="Done. The tests pass."))
            note("test-checkout finished: its card for a few seconds, then a finished row")
            await asyncio.sleep(12)
            await asyncio.gather(*(http.post("/hook/claude/stop", json=payload(s, "Stop", last_assistant_message="Done."))
                                   for s in (b, c)))
            note("test-billing and test-docs finished together: two cards one after the other")
            await asyncio.sleep(18)
            note("passive round over (rows stay: run 'clear' to remove them)")
            return
        if mode == "ask":
            note("question 1 is on the beaver: touch Yes or No")
            note(f"answer 1: {await ask(a, 'I updated the three files and ran the tests. Should I commit?')!r}")
            await asyncio.sleep(3)
            note("questions 2 and 3 arrive together: answer the one on the screen, the other should follow")
            second, third = await asyncio.gather(
                ask(b, "The export works now. Want me to delete the old branch?"),
                ask(c, "The docs are rebuilt. Should I open a pull request?"))
            note(f"answer 2 (test-billing): {second!r}   answer 3 (test-docs): {third!r}")
            return
        raise SystemExit(__doc__)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else ""))
