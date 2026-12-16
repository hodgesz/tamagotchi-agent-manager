"""The v1 cards on a stand-in beaver: what the Mac half sends and accepts for each thing you can do on the device.

    ./run.sh e2e-v1      prints one PASS/FAIL line per check

A lab of its own (random port, no voice, a fake speech-to-text, temporary files) and a stand-in beaver that speaks
the lab firmware's side of the protocol: tap, menu, choose, hold-to-talk. It does not run the firmware's touch code
(the 5 s countdown, the swipes): that needs the real beaver. Nothing here touches the live lab or the physical beaver.
"""
import asyncio
import json
import os

os.environ["BEAVER_NO_DESKTOP"] = "1"  # never the real clipboard, windows or keyboard
import re
import sys
import time
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(LAB / "backend"), str(LAB / "e2e")]
import httpx  # noqa: E402
import uvicorn  # noqa: E402
import websockets  # noqa: E402
from board_check import LIMITS, setup_files  # noqa: E402
from emulator_check import SECRET, check, free_port, results  # noqa: E402
import watch_serve  # noqa: E402
from watch_serve import create_watch_app  # noqa: E402
watch_serve.REWAKE_DELIVERY = True  # the rewake checks still prove the mechanism

CARD = 2.0
HEARD: list[str] = []  # what the fake speech-to-text hears next
TITLES = {"c1": "Checkout refactor", "c2": "Billing export", "c3": "Docs cleanup"}


async def transcribe(_pcm: bytes) -> str:
    return HEARD.pop(0) if HEARD else ""


class Lab:
    def __init__(self, files: dict):
        self.port = free_port()
        self.app = create_watch_app(
            SECRET, speaker=None, card_seconds=CARD, usage_file=files["usage"], transcripts=files["transcripts"],
            codex_index=None, codex_sessions=files["codex_root"], state_file=files["state"], codex_limits=LIMITS,
            transcribe=transcribe, v1=True, approvals=True)
        self._server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning"))

    async def __aenter__(self):
        self._task = asyncio.create_task(self._server.serve())
        while not self._server.started:
            await asyncio.sleep(0.05)
        return self

    async def __aexit__(self, *_):
        self._server.should_exit = True
        await self._task


class Beaver:
    """The lab firmware's side of the protocol, and everything the lab sent it."""

    def __init__(self, port: int):
        self.port, self.log, self.turn = port, [], 0

    async def __aenter__(self):
        self._ws = await websockets.connect(f"ws://127.0.0.1:{self.port}/ws?token={SECRET}")
        await self.send({"type": "hello", "stream": True, "board": True})
        self._task = asyncio.create_task(self._read())
        return self

    async def _read(self):
        try:
            async for raw in self._ws:
                if isinstance(raw, str):
                    self.log.append(json.loads(raw))
        except websockets.ConnectionClosed:
            pass

    async def __aexit__(self, *_):
        self._task.cancel()
        await self._ws.close()

    async def send(self, msg: dict) -> None:
        await self._ws.send(json.dumps(msg))

    def last(self, kind: str) -> dict | None:
        return next((m for m in reversed(self.log) if m.get("type") == kind), None)

    @property
    def card(self) -> dict | None:
        """The decision card on the screen now."""
        card = self.last("choice")
        return card if card and card.get("id") else None

    @property
    def board(self) -> dict:
        return self.last("board") or {}

    async def choose(self, index: int) -> None:
        await self.send({"type": "choose", "id": self.card["id"], "index": index})

    async def hold(self, words: str, seconds: float = 1.0) -> None:
        """Hold and speak: the fake speech-to-text returns `words` for this recording."""
        self.turn += 1
        if words:
            HEARD.append(words)
        await self.send({"type": "ptt_start", "turn": self.turn})
        await self._ws.send(b"\0" * int(32000 * seconds))
        await self.send({"type": "ptt_end", "turn": self.turn})


class Page:
    """The Watcher page's socket: every line the lab speaks arrives here as text."""

    def __init__(self, port: int):
        self.port, self.said = port, []

    async def __aenter__(self):
        self._ws = await websockets.connect(f"ws://127.0.0.1:{self.port}/watch/ws?token={SECRET}")
        self._task = asyncio.create_task(self._read())
        return self

    async def _read(self):
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                if msg.get("type") == "speak":
                    self.said.append(msg["text"])
        except websockets.ConnectionClosed:
            pass

    async def __aexit__(self, *_):
        self._task.cancel()
        await self._ws.close()


async def until(test, timeout: float = 6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = test()
        if value:
            return value
        await asyncio.sleep(0.05)
    return None


def rows(board: dict) -> dict:
    return {r.get("title"): r["state"] for r in board.get("rows", [])}


async def main() -> int:
    files = setup_files()
    paths = {}
    for sid, title in TITLES.items():
        paths[sid] = files["transcripts"] / "p" / f"{sid}.jsonl"
        paths[sid].write_text(json.dumps({"type": "ai-title", "aiTitle": title}) + "\n")

    async with Lab(files) as lab, Beaver(lab.port) as beaver, Page(lab.port) as page, \
            httpx.AsyncClient(base_url=f"http://127.0.0.1:{lab.port}", timeout=120,
                              headers={"X-Beaver-Token": SECRET}) as http:

        def payload(sid: str, event: str, **extra) -> dict:
            return {"session_id": sid, "cwd": "/Users/me/code/webapp", "hook_event_name": event,
                    "transcript_path": str(paths[sid]), **extra}

        async def started(sid: str) -> None:
            await http.post("/hook/claude", json=payload(sid, "UserPromptSubmit"))

        def stop(sid: str, message: str) -> asyncio.Task:
            """A turn that ends: the blocking Stop hook, which waits for the beaver when the turn ends on a question."""
            return asyncio.create_task(http.post("/hook/claude/stop", json=payload(sid, "Stop", last_assistant_message=message)))

        def answer(task: asyncio.Task) -> str | None:
            if not task.done():
                return None
            body = task.result().content
            if not body:
                return ""
            reply = json.loads(body)
            # The same words are shown to you in Claude Code, labeled as the beaver's (Dec 4)
            if reply.get("systemMessage") != f"From the beaver: {reply.get('reason')}":
                return "(no systemMessage)"
            return reply.get("reason")

        async def done(task: asyncio.Task, timeout: float = 5.0) -> bool:
            return bool(await until(task.done, timeout))

        def card_for(title: str):
            return lambda: beaver.card if beaver.card and beaver.card.get("title") == title else None

        await until(lambda: beaver.last("board"))

        # 1. A tap on an empty spot: nothing opens (Dec 4: no "Ask me"; hold anywhere and ask instead).
        await started("c1")
        await until(lambda: rows(beaver.board).get(TITLES["c1"]) == "working")
        before = len(page.said)
        await beaver.send({"type": "tap"})
        await asyncio.sleep(1.0)
        check("Tap", "a tap on an empty spot opens no card and says nothing", beaver.card is None and len(page.said) == before,
              f"card={beaver.card} said={page.said[before:]}")

        # 2. The control center (Dec 15): Home first, then the sound tile, which stays open as it moves the mode on.
        closed_before = len([m for m in beaver.log if m.get("type") == "choice" and m.get("id") is None])
        await beaver.send({"type": "menu"})
        card = await until(card_for("Control center"))
        check("Control center", "Home, Sound, Volume, Usage and DevinDash, acting at once",
              bool(card) and card["options"] == ["Home", "Sound: Talk", "Volume: High", "Usage", "DevinDash"]
              and card.get("instant") is True,
              str(card))
        first = card["id"] if card else None
        await beaver.choose(1)
        card = await until(lambda: beaver.card if beaver.card and beaver.card["options"][1] == "Sound: Chime" else None)
        check("Control center", "the sound tile moves Talk to Chime and the same control center stays open",
              bool(card) and card["id"] == first and bool(await until(lambda: beaver.board.get("sound") == "chime"))
              and not [m for m in beaver.log if m.get("type") == "choice" and m.get("id") is None][closed_before:],
              str(card))
        for want, label in (("silent", "Sound: Silent"), ("talk", "Sound: Talk")):  # round the modes back to Talk
            await beaver.choose(1)
            await until(lambda: beaver.board.get("sound") == want and beaver.card and beaver.card["options"][1] == label)
        await beaver.choose(-1)
        check("Control center", "a touch outside closes it and changes nothing else",
              bool(await until(lambda: beaver.card is None)) and beaver.board.get("sound") == "talk" and not beaver.board.get("focus"))
        await beaver.send({"type": "menu"})
        await until(card_for("Control center"))
        await beaver.choose(0)
        check("Control center", "Home takes the beaver to its own screen",
              bool(await until(lambda: (beaver.last("goto") or {}).get("view") == "home")))
        await until(lambda: beaver.card is None)
        await beaver.send({"type": "menu"})
        await until(card_for("Control center"))
        await beaver.choose(3)
        check("Control center", "Usage opens the Usage page", bool(await until(lambda: (beaver.last("goto") or {}).get("view") == "limits")))
        await until(lambda: beaver.card is None)

        # 3. A turn that just ends.
        before = len(page.said)
        finished = stop("c1", "All done. The tests pass.")
        check("Finished", "a turn that ends without a question does not wait for the beaver", await done(finished) and answer(finished) == "")
        await until(lambda: len(page.said) > before)
        check("Finished", "it is said once, with the chat's name", len(page.said) == before + 1 and TITLES["c1"] in page.said[-1], str(page.said[before:]))
        check("Finished", "the row stays as finished", rows(beaver.board).get(TITLES["c1"]) == "finished", str(rows(beaver.board)))

        # 4. A turn that ends on a yes/no question.
        await started("c1")
        ask = stop("c1", "I updated the three files and ran the tests. Should I commit?")
        card = await until(card_for(TITLES["c1"]))
        check("Yes/No", "the card names the agent and the chat, and the question carries what it is about",
              bool(card) and card["agent"] == "Claude Code" and "ran the tests" in card["question"]
              and card["question"].endswith("Should I commit?") and card["options"] == ["Yes", "No"], str(card))
        check("Later", "the card names its chat's board row by the row's own key, where Later brings it back",
              bool(card) and card.get("key") == "claude:c1" and "claude:c1" in [r.get("key") for r in beaver.board.get("rows", [])],
              f"card key={card and card.get('key')} rows={[r.get('key') for r in beaver.board.get('rows', [])]}")
        await beaver.choose(0)
        check("Yes/No", "Yes goes back to that chat as its answer and the card closes",
              await done(ask) and answer(ask) == "Yes" and bool(await until(lambda: beaver.card is None)), str(answer(ask)))

        # 4b. An open question gets one Reply button, no Yes / No.
        await started("c1")
        ask = stop("c1", "Hi! I am in the scratch folder, ready to help. What do you want to do today?")
        card = await until(card_for(TITLES["c1"]))
        check("Open question", "no Yes / No: only a Reply button",
              bool(card) and card["options"] == [] and card.get("other") is True and card.get("other_label") == "Reply", str(card))
        await beaver.hold("Write a haiku about beavers.")
        draft_card = await until(lambda: beaver.card if beaver.card and beaver.card.get("title", "").startswith("Your words") else None)
        if draft_card:
            await beaver.choose(0)
        check("Open question", "the spoken answer, sent from its draft, goes to the chat",
              await done(ask) and answer(ask) == "Write a haiku about beavers.", str(answer(ask)))
        await until(lambda: beaver.card is None)

        # 5. Two chats ask at almost the same time.
        await started("c1")
        await started("c2")
        first = stop("c1", "I updated the three files and ran the tests. Should I commit?")
        card1 = await until(card_for(TITLES["c1"]))
        second = stop("c2", "The export works now. Want me to delete the old branch?")
        await asyncio.sleep(1.0)
        check("Two questions", "the second question waits: the first stays on the screen",
              bool(card1) and beaver.card is not None and beaver.card["id"] == card1["id"], str(beaver.card))
        print(f"      board while both wait: {rows(beaver.board)}")
        await beaver.choose(1)
        check("Two questions", "No answers the first chat only", await done(first) and answer(first) == "No" and not second.done(),
              f"first={answer(first)} second done={second.done()}")
        card2 = await until(card_for(TITLES["c2"]))
        check("Two questions", "the second question comes up by itself", bool(card2), str(beaver.card))
        if card2:
            await beaver.choose(0)
        check("Two questions", "and Yes answers the second chat", await done(second) and answer(second) == "Yes", str(answer(second)))
        await until(lambda: beaver.card is None)

        # 5b. A question too long for the screen gets no Yes/No.
        await started("c2")
        long = stop("c2", "I can go ahead with " + "a very careful and slow migration of every table " * 6 + "now?")
        check("Long question", "the turn ends without a card: no Yes under a question you cannot read",
              await done(long) and answer(long) == "" and beaver.card is None, f"card={beaver.card}")
        check("Long question", "the row says it needs you", rows(beaver.board).get(TITLES["c2"]) == "waiting", str(rows(beaver.board)))

        # 5c. Answered on the Mac while the card is up: the card goes by itself.
        await started("c2")
        mac = stop("c2", "The export works now. Want me to delete the old branch?")
        await until(card_for(TITLES["c2"]))
        await started("c2")  # you typed in the chat on the Mac
        check("Answered on the Mac", "the card goes by itself and the hook ends with no answer",
              await done(mac, 6.0) and answer(mac) == "" and bool(await until(lambda: beaver.card is None)), f"card={beaver.card}")

        # 5e. Silent: no sound, but the answer still reaches the screen.
        await beaver.send({"type": "menu"})
        await until(card_for("Control center"))
        for want, label in (("chime", "Sound: Chime"), ("silent", "Sound: Silent")):  # the sound tile: Talk, Chime, Silent
            await beaver.choose(1)
            await until(lambda: beaver.board.get("sound") == want and beaver.card and beaver.card["options"][1] == label)
        await beaver.choose(-1)
        await until(lambda: beaver.board.get("muted") is True and beaver.card is None)
        heard = len([m for m in beaver.log if m.get("type") == "speak"])
        await beaver.hold("What's running?")  # asked out loud: the answer comes as a line on the screen
        line = await until(lambda: [m for m in beaver.log if m.get("type") == "speak"][heard:] or None)
        check("Mute", "muted, the answer still comes to the beaver as a line on the screen",
              bool(line) and bool(line[0]["text"]), str(line))
        await beaver.send({"type": "menu"})
        await until(card_for("Control center"))
        await beaver.choose(0)
        await until(lambda: beaver.board.get("muted") is False and beaver.card is None)

        # 6. A question waits.
        await started("c1")
        ask = stop("c1", "The migration is ready. Should I run it?")
        card1 = await until(card_for(TITLES["c1"]))

        # 7. The beaver drops off the network with the question up, and comes back.
        await beaver._ws.close()
        await asyncio.sleep(0.5)
        async with Beaver(lab.port) as again:
            card = await until(lambda: again.card)
            check("Reconnect", "a beaver that reconnects gets the waiting question again",
                  bool(card) and bool(card1) and card["id"] == card1["id"], str(card))
            await again.choose(0)
            check("Reconnect", "and can answer it", await done(ask) and answer(ask) == "Yes", str(answer(ask)))

    async with Lab(files) as lab, Beaver(lab.port) as beaver, Page(lab.port) as page, \
            httpx.AsyncClient(base_url=f"http://127.0.0.1:{lab.port}", timeout=120,
                              headers={"X-Beaver-Token": SECRET}) as http:

        def payload(sid: str, event: str, **extra) -> dict:  # noqa: F811
            return {"session_id": sid, "cwd": "/Users/me/code/webapp", "hook_event_name": event,
                    "transcript_path": str(paths[sid]), **extra}

        def stop(sid: str, message: str) -> asyncio.Task:  # noqa: F811
            return asyncio.create_task(http.post("/hook/claude/stop", json=payload(sid, "Stop", last_assistant_message=message)))

        def answer(task: asyncio.Task) -> str | None:  # noqa: F811
            if not task.done():
                return None
            body = task.result().content
            return json.loads(body).get("reason") if body else ""

        async def done(task: asyncio.Task, timeout: float = 5.0) -> bool:  # noqa: F811
            return bool(await until(task.done, timeout))

        def card_for(title: str):  # noqa: F811
            return lambda: beaver.card if beaver.card and beaver.card.get("title") == title else None

        def draft():
            return beaver.card if beaver.card and beaver.card.get("title", "").startswith("Your words") else None

        question = "The migration is ready. Should I run it?"
        words = "Use the staging database, not production."

        # 8. A spoken answer: always a draft first, then Send.
        await http.post("/hook/claude", json=payload("c2", "UserPromptSubmit"))
        ask = stop("c2", question)
        await until(card_for(TITLES["c2"]))
        await beaver.hold(words)
        card = await until(draft)
        check("Voice", "spoken words come back as a draft with Send, Delete and Redo, and nothing is sent yet",
              bool(card) and card["question"] == words and card["options"] == ["Send", "Delete"]
              and card.get("other_label") == "Redo" and not ask.done(), str(card))
        if card:
            await beaver.choose(0)
        check("Voice", "Send gives the chat exactly those words", await done(ask) and answer(ask) == words, str(answer(ask)))
        await until(lambda: beaver.card is None)

        # 9. Redo: the new words replace the draft.
        await http.post("/hook/claude", json=payload("c2", "UserPromptSubmit"))
        ask = stop("c2", question)
        await until(card_for(TITLES["c2"]))
        await beaver.hold("Use the stating database.")
        first_draft = await until(draft)
        await beaver.hold(words)  # Redo on the device: hold and say it again
        card = await until(lambda: draft() if draft() and draft()["question"] == words else None)
        check("Voice", "Redo: saying it again replaces the draft, and still nothing is sent",
              bool(first_draft) and bool(card) and not ask.done(), str(beaver.card))
        if card:
            await beaver.choose(0)
        check("Voice", "and Send gives the chat the new words only", await done(ask) and answer(ask) == words, str(answer(ask)))
        await until(lambda: beaver.card is None)

        # 10. Delete: the words go, the question should still be answerable.
        await http.post("/hook/claude", json=payload("c2", "UserPromptSubmit"))
        ask = stop("c2", question)
        asked = await until(card_for(TITLES["c2"]))
        await beaver.hold("Never mind that.")
        if await until(draft):
            await beaver.choose(1)
        back = await until(card_for(TITLES["c2"]), 3.0)
        check("Voice", "Delete throws the words away and the Yes/No question comes back",
              bool(back) and not ask.done(), f"card={beaver.card} hook answered={answer(ask)!r}")
        if back:
            await beaver.choose(0)
            await done(ask)
        print(f"      after Delete: card={'question back' if back else beaver.card}, row={rows(beaver.board)}, said={page.said[-2:]}")

        # 11. A hold too short to be words, and a hold nobody understood.
        before = len(page.said)
        await beaver.hold("", seconds=0.1)
        await asyncio.sleep(1.0)
        print(f"      a 0.1 s hold with no card: said={page.said[before:]}")
        before = len(page.said)
        await beaver.hold("", seconds=1.5)
        await until(lambda: len(page.said) > before, 3.0)
        print(f"      a 1.5 s hold nobody understood: said={page.said[before:]}")

        # 12. Claude Code's own question tool.
        tool = {"questions": [{"question": "Which database should I use?", "header": "Database", "multiSelect": False,
                               "options": [{"label": "Postgres", "description": "x"}, {"label": "SQLite", "description": "y"},
                                           {"label": "MySQL", "description": "z"}]}]}
        ask = asyncio.create_task(http.post("/hook/claude/permission", json=payload(
            "c3", "PermissionRequest", tool_name="AskUserQuestion", tool_input=tool)))
        card = await until(card_for(TITLES["c3"]))
        check("Question tool", "one question with three options shows the three as buttons",
              bool(card) and card["question"] == "Which database should I use?" and card["options"] == ["Postgres", "SQLite", "MySQL"], str(card))
        if card:
            await beaver.choose(2)
        await done(ask)
        body = json.loads(ask.result().content or b"{}") if ask.done() else {}
        answers = body.get("hookSpecificOutput", {}).get("decision", {}).get("updatedInput", {}).get("answers")
        check("Question tool", "the touched option is the tool's answer", answers == {"Which database should I use?": "MySQL"}, str(body))
        two = {"questions": tool["questions"] + [{"question": "And which region?", "header": "Region", "multiSelect": False,
                                                    "options": [{"label": "EU"}, {"label": "US"}]}]}
        reply = await http.post("/hook/claude/permission", json=payload("c3", "PermissionRequest", tool_name="AskUserQuestion", tool_input=two))
        check("Question tool", "two questions at once stay on the Mac: no card, no answer from the beaver",
              reply.status_code == 200 and not reply.content and beaver.card is None, str(reply.content))

        # 12b. Permission requests: a short command gets Yes/No, a tool the screen cannot show gets only No.
        short = asyncio.create_task(http.post("/hook/claude/permission", json=payload(
            "c3", "PermissionRequest", tool_name="Bash", tool_input={"command": "git status"})))
        card = await until(card_for(TITLES["c3"]))
        check("Permission", "a short command shows Allow it to run git status? with Yes and No",
              bool(card) and card["question"] == "Allow it to run git status?" and card["options"] == ["Yes", "No"], str(card))
        if card:
            await beaver.choose(0)
        await done(short, 8.0)
        body = json.loads(short.result().content or b"{}") if short.done() else {}
        check("Permission", "Yes on the card allows it", body.get("hookSpecificOutput", {}).get("decision", {}).get("behavior") == "allow", str(body))
        await until(lambda: beaver.card is None)
        tool = asyncio.create_task(http.post("/hook/claude/permission", json=payload(
            "c3", "PermissionRequest", tool_name="Artifact", tool_input={"action": "read", "url": "https://claude.ai/artifact/x"})))
        card = await until(card_for(TITLES["c3"]))
        check("Permission", "a tool shows everything it would do, with Yes and No like any request (Dec 4)",
              bool(card) and card["options"] == ["Yes", "No"] and "Use artifact" in card["question"]
              and "claude.ai/artifact/x" in card["question"], str(card))
        if card:
            await beaver.choose(1)
        await done(tool, 8.0)
        body = json.loads(tool.result().content or b"{}") if tool.done() else {}
        check("Permission", "No on the card denies it", body.get("hookSpecificOutput", {}).get("decision", {}).get("behavior") == "deny", str(body))
        await until(lambda: beaver.card is None)

        # 12d. Codex review fixes: an edit gets only No; spoken words never press a permission button or Send.
        edit = asyncio.create_task(http.post("/hook/claude/permission", json=payload(
            "c3", "PermissionRequest", tool_name="Edit", tool_input={"file_path": "/Users/me/code/webapp/app.py"})))
        card = await until(card_for(TITLES["c3"]))
        check("Codex fixes", "an edit shows the file and its change, with Yes and No (Dec 4)",
              bool(card) and card["options"] == ["Yes", "No"] and card["question"].startswith("Allow it? Edit "), str(card))
        await beaver.hold("yes")
        await asyncio.sleep(1.5)
        check("Codex fixes", "a spoken yes does not approve it: the card is still there", beaver.card is not None and not edit.done(),
              f"card={beaver.card} done={edit.done()}")
        if beaver.card:
            await beaver.choose(1)
        await done(edit, 8.0)
        await until(lambda: beaver.card is None)
        await http.post("/hook/claude", json=payload("c2", "UserPromptSubmit"))
        ask = stop("c2", "The migration is ready. Should I run it?")
        await until(card_for(TITLES["c2"]))
        await beaver.hold("Use the staging database.")
        await until(draft)
        await beaver.hold("Send")  # saying "Send" over the draft
        replaced = await until(lambda: draft() if draft() and draft()["question"] == "Send" else None)
        check("Codex fixes", "saying Send over a draft does not send it: the words become the new draft",
              bool(replaced) and not ask.done(), f"card={beaver.card} done={ask.done()}")
        if beaver.card:
            await beaver.choose(1)  # Delete
        back = await until(card_for(TITLES["c2"]))
        if back:
            await beaver.choose(1)
        await done(ask)
        await until(lambda: beaver.card is None)

        # 12c. A chat at rest, woken by its own background hook (asyncRewake): no clipboard, no window focus.
        await http.post("/hook/claude", json=payload("c1", "UserPromptSubmit"))
        await http.post("/hook/claude/stop", json=payload("c1", "Stop", last_assistant_message="Done. The tests pass."))
        hook = asyncio.create_task(http.post("/hook/claude/wait-reply", json=payload("c1", "Stop")))
        await asyncio.sleep(0.5)
        check("Rewake", "the hook of a chat at rest waits", not hook.done())
        before = len(page.said)
        await beaver.send({"type": "row_target", "key": "claude:c1"})  # "Hold to reply" on the chat's row
        await beaver.hold("Now add a test for the empty cart.")
        card = await until(draft)
        check("Rewake", "the reply is a draft first, and the hook still waits", bool(card) and not hook.done(), str(card))
        if card:
            await beaver.choose(0)
        check("Rewake", "Send gives the hook exactly those words",
              await done(hook, 6.0) and hook.result().content == b"Now add a test for the empty cart.", str(hook.result().content if hook.done() else None))
        await until(lambda: len(page.said) > before)
        check("Rewake", "the beaver says it was sent to that chat", any("Sent to Claude Code on Checkout refactor" in x for x in page.said[before:]),
              str(page.said[before:]))
        # The real hook script: a signed call, and exit 2 with the words on stderr (what wakes the chat).
        env_file = Path(files["state"]).parent / "hook.env"
        env_file.write_text(f"BEAVER_SECRET={SECRET}\n")
        real = await asyncio.create_subprocess_exec(
            "/usr/bin/python3", str(LAB / "scripts" / "beaver_hook.py"), "rewake", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "WATCH_PORT": str(lab.port), "BEAVER_ENV_FILE": str(env_file)})
        real.stdin.write(json.dumps(payload("c1", "Stop")).encode())
        real.stdin.close()
        await asyncio.sleep(1.0)
        await beaver.send({"type": "row_target", "key": "claude:c1"})
        await beaver.hold("Ship it.")
        if await until(draft):
            await beaver.choose(0)
        out, err = await asyncio.wait_for(real.communicate(), 10)
        check("Rewake", "the real hook script exits 2 with the words on stderr", real.returncode == 2 and err == b"Ship it.",
              f"code={real.returncode} err={err!r}")
        typed = asyncio.create_task(http.post("/hook/claude/wait-reply", json=payload("c2", "Stop")))
        await asyncio.sleep(0.3)
        await http.post("/hook/claude", json=payload("c2", "UserPromptSubmit"))  # you typed on the Mac instead
        check("Rewake", "typing on the Mac lets the waiting hook go with nothing",
              await done(typed, 3.0) and typed.result().content == b"", str(typed.result().content if typed.done() else None))

        # 13. Three chats finish within a second.
        for sid in TITLES:
            await http.post("/hook/claude", json=payload(sid, "UserPromptSubmit"))
        before, shown = len(page.said), len(beaver.log)
        await asyncio.gather(*(http.post("/hook/claude/stop", json=payload(sid, "Stop", last_assistant_message="Done.")) for sid in TITLES))
        await asyncio.sleep(CARD * 3 + 2)
        said = page.said[before:]
        cards = [m.get("title") for m in beaver.log[shown:] if m.get("type") == "agent_card" and m.get("agent")]
        check("Three finish", "each one is said once", sorted(t for t in TITLES.values() if any(t in s for s in said)) == sorted(TITLES.values())
              and len(said) == 3, str(said))
        check("Three finish", "all three rows end as finished", [rows(beaver.board).get(t) for t in TITLES.values()] == ["finished"] * 3, str(rows(beaver.board)))
        print(f"      said: {said}\n      cards shown, in order: {cards}")

        # 14. Prove the LAN path, then check every frame from the very first state (Dec 15).
        import hmac, secrets as _secrets

        def mac(*parts):
            return hmac.digest(SECRET.encode(), ":".join(parts).encode(), "sha256")

        async with websockets.connect(f"ws://127.0.0.1:{lab.port}/ws") as raw:
            first = json.loads(await raw.recv())
            nonce = first.get("nonce", "")
            mine = _secrets.token_hex(16)
            await raw.send(json.dumps({"type": "auth", "nonce": mine, "proof": mac("device", "lan", nonce, mine).hex()}))
            welcome = json.loads(await raw.recv())
            proved = check("Handshake", "the lab proves the LAN path without a secret in the URL",
                           first.get("type") == "challenge" and welcome.get("type") == "welcome"
                           and hmac.compare_digest(welcome.get("proof", ""), mac("server", "lan", mine, nonce).hex()))
            got_board = False
            if proved:
                key = mac("session", "lan", nonce, mine)

                def tag(prefix, counter, data):
                    return hmac.digest(key, prefix + counter.to_bytes(8, "big") + data, "sha256")[:16]

                hello = json.dumps({"type": "hello", "stream": True, "board": True})
                await raw.send(tag(b"dt", 0, hello.encode()).hex() + hello)
                for counter in range(10):
                    wire = await asyncio.wait_for(raw.recv(), 3)
                    if isinstance(wire, bytes):
                        if not hmac.compare_digest(wire[:16], tag(b"sb", counter, wire[16:])):
                            break
                        continue
                    if not hmac.compare_digest(wire[:32], tag(b"st", counter, wire[32:].encode()).hex()):
                        break
                    if json.loads(wire[32:]).get("type") == "board":
                        got_board = True
                        break
            check("Handshake", "a tagged hello gets an authenticated screen", got_board)
        refused = False
        async with websockets.connect(f"ws://127.0.0.1:{lab.port}/ws") as raw:
            first = json.loads(await raw.recv())
            await raw.send(json.dumps({"type": "auth", "nonce": "0" * 32, "proof": "f" * 64}))
            try:
                await asyncio.wait_for(raw.recv(), 3)
            except websockets.ConnectionClosed as closed:
                refused = closed.code == 4401
        check("Handshake", "a wrong proof is refused (4401)", refused)

    import watch_serve as ws_module
    q = {"options": [{"label": "Delete"}, {"label": "Keep it"}]}
    check("Codex fixes", "'Do not delete' stays your words, not the Delete option",
          ws_module.pick_option(q, "Do not delete") == "Do not delete" and ws_module.pick_option(q, "delete") == "Delete"
          and ws_module.pick_option(q, "the second one") == "Keep it", "")
    failed = [r for r in results if not r[2]]
    for idea, name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  [{idea}] {name}" + ("" if ok else f"\n      {detail}"))
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
