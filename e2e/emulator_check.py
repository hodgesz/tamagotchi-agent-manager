"""End-to-end check of the lab through the emulated device.

Starts the lab server in this process (real speech from `say`, a scripted Devin, a scripted transcriber and a
clock the test can move), opens the repo's own browser beaver at /device in headless Chromium with a fake
microphone, and drives it the way a person drives the device: watch the screen, tap, hold to talk.

    ./run.sh e2e            prints one PASS/FAIL line per check and saves screenshots under e2e/shots/

What this cannot show: the real firmware, the real Devin API, real speech recognition, and real Claude Code hooks.
"""
from __future__ import annotations
import os as _os
_os.environ["BEAVER_NO_DESKTOP"] = "1"  # never the real clipboard, windows or keyboard

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import uvicorn
from playwright.async_api import async_playwright

LAB = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(LAB / "backend")]

from devin import SessionInfo  # noqa: E402
from watch_serve import SaySpeaker, create_watch_app  # noqa: E402

SHOTS = LAB / "e2e" / "shots"
CARD = 4.0  # seconds a card stays on screen in this run (6 in the real server); it must outlast the spoken line
TRANSCRIPTS = Path(tempfile.mkdtemp(prefix="beaver-e2e-transcripts-"))
APPROVE = 20.0  # seconds a permission request waits for the beaver, as in the real server
SECRET = "e2e-secret-0123456789abcdef"
results: list[tuple[str, str, bool, str]] = []


def check(idea: str, name: str, ok: bool, detail: str = "") -> bool:
    results.append((idea, name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  [{idea}] {name}" + (f"  ->  {detail}" if detail and not ok else ""), flush=True)
    return bool(ok)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def session(sid, title, detail, *, pr=None, status="running", tags=("beaver",)):
    return SessionInfo(
        session_id=sid, devin_id=f"devin-{sid}", url="", title=title, status=status, status_detail=detail,
        tags=list(tags), pull_requests=[{"pr_url": f"https://github.com/a/b/pull/{pr}"}] if pr else [],
        created_at=0, updated_at=0,
    )


class ScriptedDevin:
    def __init__(self):
        self.sessions: dict[str, SessionInfo] = {}
        self.messages: dict[str, dict] = {}
        self.sent: list[tuple[str, str]] = []
        self.created: list[str] = []

    def put(self, sid, title, detail, **kw):
        self.sessions[sid] = session(sid, title, detail, **kw)

    async def list_sessions(self, first=100):
        return list(self.sessions.values())

    async def latest_devin_message(self, sid):
        return self.messages.get(sid)

    async def send_message(self, sid, text):
        self.sent.append((sid, text))
        return {}

    async def create_session(self, prompt, title=None, tags=None, max_acu_limit=None):
        self.created.append(prompt)
        self.put(f"new-{len(self.created)}", prompt, "working")


class Clock:
    offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


class Ears:
    """Stands in for speech recognition: returns the next scripted line for whatever audio arrives."""

    def __init__(self):
        self.lines: list[str] = []
        self.heard_bytes: list[int] = []

    async def __call__(self, pcm: bytes) -> str:
        self.heard_bytes.append(len(pcm))
        return self.lines.pop(0) if self.lines else ""


class Server:
    def __init__(self, **kwargs):
        self.port = free_port()
        kwargs.setdefault("usage_file", None)  # the real monitor file would change the idle captions
        self.app = create_watch_app(SECRET, speaker=SaySpeaker(), **kwargs)
        self._server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning"))
        self._task: asyncio.Task | None = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def __aenter__(self):
        self._task = asyncio.create_task(self._server.serve())
        while not self._server.started:
            await asyncio.sleep(0.05)
        return self

    async def __aexit__(self, *_):
        self._server.should_exit = True
        await self._task


class Beaver:
    """The emulated device: one browser page on /device, plus a record of every frame on its socket."""

    def __init__(self, page, base):
        self.page, self.base = page, base
        self.speaks: list[dict] = []      # speak headers received
        self.audio: dict[int, int] = {}   # speak id -> PCM bytes received
        self.ended: set[int] = set()
        self.played: list[int] = []       # speak_done ids the device sent back
        self.sent: list[dict] = []
        self.transcripts: list[str] = []
        self.states: list[dict] = []
        self.errors: list[str] = []
        page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.on("websocket", self._socket)

    def _socket(self, ws):
        def received(frame):
            if isinstance(frame, (bytes, bytearray)):
                speak_id = int.from_bytes(frame[:4], "little")
                self.audio[speak_id] = self.audio.get(speak_id, 0) + len(frame) - 4
                return
            msg = json.loads(frame)
            kind = msg.get("type")
            if kind == "speak":
                self.speaks.append(msg)
            elif kind == "speak_end":
                self.ended.add(msg["id"])
            elif kind == "transcript":
                self.transcripts.append(msg["text"])
            elif kind == "state":
                self.states.append(msg)

        def sent(frame):
            if isinstance(frame, str):
                msg = json.loads(frame)
                self.sent.append(msg)
                if msg.get("type") == "speak_done":
                    self.played.append(msg.get("id"))

        ws.on("framereceived", received)
        ws.on("framesent", sent)

    async def open(self, token=SECRET):
        await self.page.goto(f"{self.base}/device?token={token}")
        await self.page.wait_for_timeout(600)
        button = self.page.locator("#enable-audio")
        if await button.is_visible():
            await button.click()

    async def mood_is(self, mood: str) -> bool:
        return await self.mood() == mood

    async def caption_is(self, text: str) -> bool:
        return (await self.caption()).split(" \u00b7 ")[0].strip() == text

    async def mood(self) -> str:
        return await self.page.get_attribute("#screen", "data-mood") or ""

    async def caption(self) -> str:
        loc = self.page.locator("#caption")
        return (await loc.inner_text()).strip() if await loc.is_visible() else ""

    async def _talk_point(self):
        box = await self.page.locator("#talk").bounding_box()
        return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

    async def tap(self):
        x, y = await self._talk_point()
        await self.page.mouse.move(x, y)
        await self.page.mouse.down()
        await self.page.wait_for_timeout(60)
        await self.page.mouse.up()

    async def hold_and_say(self, ears: Ears, line: str, seconds: float = 1.6):
        """Hold the beaver while the fake microphone runs; the scripted ears decide what was 'said'."""
        ears.lines.append(line)
        x, y = await self._talk_point()
        await self.page.mouse.move(x, y)
        await self.page.mouse.down()
        await self.page.wait_for_timeout(int(seconds * 1000))
        await self.page.mouse.up()

    def said(self, text: str, start: int = 0) -> dict | None:
        return next((s for s in self.speaks[start:] if s["text"] == text), None)

    async def hears(self, text: str, *, start: int = 0, timeout: float = 12.0, prefix: bool = False) -> dict | None:
        """Wait until the device has received this line in full and reported it played."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for s in self.speaks[start:]:
                match = s["text"].startswith(text) if prefix else s["text"] == text
                if match and s["id"] in self.ended and s["id"] in self.played and self.audio.get(s["id"], 0) > 0:
                    return s
            await asyncio.sleep(0.1)
        return None

    async def shows(self, mood: str | None = None, caption: str | None = None, timeout: float = 8.0) -> bool:
        """The screen reaches this mood and caption. While 'thinking' the device adds an elapsed timer."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            shown = (await self.caption()).split(" \u00b7 ")[0].strip()
            if (mood is None or await self.mood() == mood) and (caption is None or shown == caption):
                return True
            await asyncio.sleep(0.1)
        return False

    async def settles(self, timeout: float = 10.0) -> str:
        """The mood once nothing is playing and the device is not stuck on 'thinking' after a hold."""
        deadline = time.monotonic() + timeout
        mood = ""
        while time.monotonic() < deadline:
            mood = await self.mood()
            if mood not in ("speaking", "thinking", "listening") or (mood == "listening" and not await self._recording()):
                return mood
            await asyncio.sleep(0.2)
        return mood

    async def _recording(self) -> bool:
        return "talking" in (await self.page.get_attribute("#talk", "class") or "")

    async def shot(self, name: str):
        await self.page.screenshot(path=str(SHOTS / f"{name}.png"))


async def hook(page, base, sid, event, cwd="/Users/me/code/app", **extra):
    payload = {"session_id": sid, "cwd": cwd, "hook_event_name": event, **extra}
    response = await page.request.post(f"{base}/hook/claude", data=json.dumps(payload), headers={"X-Beaver-Token": SECRET})
    return response.status


async def main() -> int:
    SHOTS.mkdir(parents=True, exist_ok=True)
    devin, clock, ears = ScriptedDevin(), Clock(), Ears()
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=[
            "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
            "--autoplay-policy=no-user-gesture-required",
        ])
        async with Server(devin_client=devin, allow_dispatch=True, devin_answers=True, transcribe=ears, clock=clock,
                          devin_poll_seconds=0.5, card_seconds=CARD, transcripts=TRANSCRIPTS, approvals=True,
                          approval_seconds=APPROVE) as srv:
            ctx = await browser.new_context(viewport={"width": 520, "height": 700}, permissions=["microphone"])
            page = await ctx.new_page()
            dev = Beaver(page, srv.base)
            watcher = srv.app.state.watcher
            await dev.open()

            # 0. Connection
            check("setup", "the device connects and shows an idle beaver", await dev.shows("idle", "No sessions"), f"{await dev.mood()} / {await dev.caption()}")
            check("setup", "the device asked for streamed speech (hello)", any(m.get("type") == "hello" for m in dev.sent))

            # 1. Watcher, fed by Claude Code hook events
            await hook(page, srv.base, "c1", "UserPromptSubmit")
            check("Watcher", "a session starts: beaver at its laptop, '1 working'", await dev.shows("thinking", "1 working"), f"{await dev.mood()} / {await dev.caption()}")
            await dev.shot("1-working")
            await hook(page, srv.base, "c1", "Notification", message="Claude needs your permission to use Bash")
            line = "Claude Code needs you on app. Permission to use Bash."
            heard = await dev.hears(line)
            check("Watcher", "permission prompt: the beaver says it out loud and the device plays it", heard is not None, f"speaks={[s['text'] for s in dev.speaks]} played={dev.played}")
            check("Watcher", "permission prompt rings the alert chime first", bool(heard and heard["alert"]))
            check("Watcher", "permission prompt: screen says 'APP needs you'", await dev.shows("idle", "APP needs you"), f"{await dev.mood()} / {await dev.caption()}")
            await dev.shot("2-needs-you")
            await hook(page, srv.base, "c1", "PostToolUse", tool_name="Bash")
            check("Watcher", "after you approve, it goes back to working", await dev.shows("thinking", "1 working"), f"{await dev.mood()} / {await dev.caption()}")
            mark = len(dev.speaks)
            await hook(page, srv.base, "c1", "Stop")
            heard = await dev.hears("Claude Code finished app.", start=mark)
            check("Watcher", "finished: the beaver says so, with no alarm", bool(heard and heard["alert"] is False), str(heard))
            check("Watcher", "finished: screen says 'All done'", await dev.shows("idle", "All done"), f"{await dev.mood()} / {await dev.caption()}")
            mark = len(dev.speaks)
            await hook(page, srv.base, "c1", "Notification", message="Claude is waiting for your input")
            await asyncio.sleep(1.0)
            check("Watcher", "the idle reminder after a finished turn says nothing new", len(dev.speaks) == mark)
            await hook(page, srv.base, "c1", "SessionEnd")
            check("Watcher", "a closed session leaves the screen", await dev.shows("idle", "No sessions"), await dev.caption())
            env = {**os.environ, "WATCH_PORT": str(srv.port)}
            script = subprocess.run(
                [str(LAB / "scripts" / "claude_hook.sh")], env=env, capture_output=True,
                input=json.dumps({"session_id": "c9", "cwd": "/x/hooktest", "hook_event_name": "UserPromptSubmit"}).encode(),
            )
            lab_secret = (LAB / "backend" / ".env").read_text() if (LAB / "backend" / ".env").exists() else ""
            await asyncio.sleep(0.8)
            check("Watcher", "the hook script prints nothing and exits 0", script.returncode == 0 and not script.stdout and not script.stderr, f"rc={script.returncode} out={script.stdout!r}")
            # The script authenticates with the lab's own secret, not this test's, so the server must refuse it.
            check("Watcher", "an event with the wrong secret is ignored", watcher.state_of("claude", "c9") is None or SECRET in lab_secret)

            # 2. Any agent: Claude Code and Devin on one beaver
            await hook(page, srv.base, "c2", "UserPromptSubmit", cwd="/Users/me/code/docs")
            devin.put("d1", "Fix the flaky checkout test", "working")
            check("Any agent", "one Claude Code and one Devin session: '2 working'", await dev.shows("thinking", "2 working"), await dev.caption())
            mark = len(dev.speaks)
            devin.messages["d1"] = {"event_id": "q1", "message": "Mock the payment client, or raise the timeout? Which do you want?"}
            devin.put("d1", "Fix the flaky checkout test", "waiting_for_user")
            question = "Devin needs you on flaky checkout. Mock the payment client, or raise the timeout? Which do you want?"
            check("Answer by voice", "Devin's question is read out on the device", await dev.hears(question, start=mark) is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Any agent", "screen names the Devin session that needs you", await dev.shows("idle", "FLAKY needs you"), await dev.caption())
            clock.offset += 1
            await hook(page, srv.base, "c2", "Notification", cwd="/Users/me/code/docs", message="Claude needs your permission to use Edit")
            check("Any agent", "both need you: screen lists both, longest wait first", await dev.shows("idle", "2 need you: FLAKY, DOCS"), await dev.caption())
            await dev.shot("3-two-need-you")
            await dev.hears("Claude Code needs you on docs. Permission to use Edit.", start=mark)

            # 3. Answer by voice (hold to talk)
            mark, sent_before = len(dev.speaks), len(dev.sent)
            await dev.hold_and_say(ears, "mock the payment client")
            sent = await dev.hears("Sent to Devin on flaky checkout.", start=mark)
            kinds = [m.get("type") for m in dev.sent[sent_before:]]
            check("Answer by voice", "holding sends ptt_start, audio and ptt_end", "ptt_start" in kinds and "ptt_end" in kinds and bool(ears.heard_bytes) and ears.heard_bytes[-1] > 8000, f"{kinds} heard={ears.heard_bytes}")
            check("Answer by voice", "the device shows what was heard", "mock the payment client" in dev.transcripts, str(dev.transcripts))
            check("Answer by voice", "the answer goes to the session that waited longest (Devin)", devin.sent == [("d1", "mock the payment client")], str(devin.sent))
            check("Answer by voice", "the beaver confirms 'Sent to ...' out loud", sent is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            devin.put("d1", "Fix the flaky checkout test", "working")
            check("Answer by voice", "after the answer the screen shows the other one still waiting", await dev.shows(None, "DOCS needs you"), await dev.caption())
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, "yes go ahead")
            cant = await dev.hears("I can't answer Claude Code on docs from here yet. Open it on your Mac.", start=mark)
            check("Answer by voice", "a Claude Code prompt cannot be answered: the beaver says so", cant is not None and len(devin.sent) == 1, f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Answer by voice", "after a hold the screen goes back to the sessions", await dev.shows("idle", "DOCS needs you", timeout=15), f"{await dev.mood()} / {await dev.caption()}")
            await hook(page, srv.base, "c2", "Stop", cwd="/Users/me/code/docs")
            await dev.hears("Claude Code finished docs.", start=mark)
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, "hello beaver")
            nothing = await dev.hears("Nothing is waiting on you.", start=mark)
            check("Answer by voice", "nothing waiting: the beaver says so", nothing is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Answer by voice", "after 'nothing waiting' the screen goes back to the sessions", await dev.shows("thinking", "1 working", timeout=15), f"{await dev.mood()} / {await dev.caption()}")
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, "")
            sorry = await dev.hears("Sorry, I did not catch that.", start=mark, timeout=6)
            check("Answer by voice", "silence: the beaver says it did not catch that", sorry is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Answer by voice", "after silence the screen goes back to the sessions", await dev.shows("thinking", "1 working", timeout=15), f"{await dev.mood()} / {await dev.caption()}")
            mark = len(dev.speaks)
            devin.messages["d1"] = {"event_id": "q2", "message": "Here is the diff:\n```\n- old\n+ new\n```\nOK?"}
            devin.put("d1", "Fix the flaky checkout test", "waiting_for_user")
            eyes = await dev.hears("Devin needs you on flaky checkout. Long question. Open it on your Mac.", start=mark)
            check("Answer by voice", "a long question or a diff becomes 'open it on your Mac'", eyes is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")

            # 4. Mood: the wait clock
            mark = len(dev.speaks)
            clock.offset += 121
            await watcher.tick()
            nag2 = await dev.hears("Devin has been waiting 2 minutes on flaky checkout.", start=mark)
            check("Mood", "after 2 minutes the beaver nags, with the chime", bool(nag2 and nag2["alert"]), f"{[s['text'] for s in dev.speaks[mark:]]}")
            caption2 = await dev.caption()
            check("Mood", "the device screen shows the wait, not only the voice", await dev.shows("idle", "FLAKY waiting 2+ min"), caption2)
            await dev.shot("4-waited-2-min")
            mark = len(dev.speaks)
            await watcher.tick()
            await asyncio.sleep(0.8)
            check("Mood", "it nags once per stage, not on every tick", len(dev.speaks) == mark, f"{[s['text'] for s in dev.speaks[mark:]]}")
            clock.offset += 240
            await watcher.tick()
            nag6 = await dev.hears("Devin has been waiting 6 minutes on flaky checkout.", start=mark)
            check("Mood", "after 6 minutes it nags again", nag6 is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Mood", "after 6 minutes the screen says so too", await dev.shows("idle", "FLAKY waiting 6+ min"), await dev.caption())

            # 5. Brief
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, "what did I miss")
            brief = await dev.hears("So far: 2 finished, 1 waiting on you. Agents waited on you", start=mark, prefix=True)
            check("Brief", "'what did I miss' gives the brief, with the minutes waited", brief is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Brief", "the question was not sent to Devin as an answer", len(devin.sent) == 1, str(devin.sent))
            await dev.settles()
            mark = len(dev.speaks)
            await dev.tap()
            again = await dev.hears(brief["text"] if brief else "?", start=mark)
            check("Brief", "a tap soon after repeats the last thing said", again is not None, f"{[s['text'] for s in dev.speaks[mark:]]} sent={[m.get('type') for m in dev.sent[-3:]]}")
            await dev.settles()
            clock.offset += 300
            mark = len(dev.speaks)
            await dev.tap()
            later = await dev.hears("Since your last check:", start=mark, prefix=True)
            check("Brief", "a tap much later gives a fresh brief instead", later is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            await dev.settles()

            # 6. No paid start from a voice command alone, even with dispatch enabled.
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, "new task: write the release notes")
            refused = await dev.hears("New tasks need voice tasks turned on.", start=mark)
            check("Dispatch", "with voice tasks off, a new task starts no session", not devin.created, str(devin.created))
            check("Dispatch", "the beaver explains why", refused is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Dispatch", "the task was not sent to the waiting session as an answer", len(devin.sent) == 1, str(devin.sent))
            await dev.settles()

            # 7. Trouble
            mark = len(dev.speaks)
            devin.put("new-1", "write the release notes", "working")  # a second session started on the Mac
            devin.put("d1", "Fix the flaky checkout test", "out_of_credits", status="suspended")
            err = await dev.hears("Devin hit an error on flaky checkout. Its session ran out of credits.", start=mark)
            check("Watcher", "an error is spoken in full (the error screen does not cut it off)", err is not None, f"speaks={[s['text'] for s in dev.speaks[mark:]]} played={dev.played[-3:]}")
            check("Watcher", "an error shows the error face and names the session", await dev.shows("error", "FLAKY hit an error"), f"{await dev.mood()} / {await dev.caption()}")
            await dev.shot("5-error")
            mark = len(dev.speaks)
            devin.put("d1", "Fix the flaky checkout test", "finished", pr=483)
            devin.put("new-1", "write the release notes", "finished", pr=484)
            a = await dev.hears("Devin finished flaky checkout. PR 483 is open.", start=mark, timeout=20)
            b = await dev.hears("Devin finished release notes. PR 484 is open.", start=mark, timeout=20)
            check("Watcher", "two sessions finishing together are both spoken, one after the other", a is not None and b is not None, f"speaks={[s['text'] for s in dev.speaks[mark:]]} played={dev.played[-4:]}")
            before = len(dev.states)
            await page.reload()
            await page.wait_for_timeout(800)
            check("setup", "a device that reconnects gets the current screen at once", len(dev.states) > before and await dev.shows("idle", "All done"), await dev.caption())
            # 8. The card: the tab title, finished or needs input, gone after a few seconds
            (TRANSCRIPTS / "web").mkdir(exist_ok=True)
            tpath = TRANSCRIPTS / "web" / "c5.jsonl"
            tpath.write_text(json.dumps({"type": "ai-title", "aiTitle": "Fix the login redirect"}) + "\n")
            web = dict(cwd="/Users/me/code/web", transcript_path=str(tpath))
            await hook(page, srv.base, "c5", "UserPromptSubmit", **web)
            mark = len(dev.speaks)
            await hook(page, srv.base, "c5", "Stop", last_assistant_message="Fixed. The redirect works now.", **web)
            check("Card", "finished: the screen shows the agent and the tab title", await dev.shows("idle", "Claude Code finished: Fix the login redirect", timeout=CARD), f"{await dev.mood()} / {await dev.caption()}")
            await dev.shot("6-card-finished")
            done = await dev.hears("Claude Code finished Fix the login redirect.", start=mark)
            check("Card", "finished: the beaver says the tab title, no alarm", bool(done and done["alert"] is False), f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Card", "the card goes away and the screen goes back to the sessions", await dev.shows("idle", "All done", timeout=CARD + 4), f"{await dev.mood()} / {await dev.caption()}")
            await hook(page, srv.base, "c5", "UserPromptSubmit", **web)
            mark = len(dev.speaks)
            reply = "I updated the redirect.\n\nShould I also add a test for the logout path?"
            await hook(page, srv.base, "c5", "Stop", last_assistant_message=reply, **web)
            check("Card", "a turn that ends on a question shows 'needs input', not 'finished'", await dev.shows("idle", "Claude Code needs input: Fix the login redirect", timeout=CARD), f"{await dev.mood()} / {await dev.caption()}")
            await dev.shot("7-card-needs-input")
            asked = await dev.hears("Claude Code needs you on Fix the login redirect. Should I also add a test for the logout path?", start=mark)
            check("Card", "the beaver reads the question out, with the chime", bool(asked and asked["alert"]), f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Card", "after the card, the screen keeps saying it needs you", await dev.shows("idle", "WEB needs you", timeout=CARD + 4), f"{await dev.mood()} / {await dev.caption()}")
            await hook(page, srv.base, "c5", "Notification", message="Claude is waiting for your input", **web)
            await asyncio.sleep(0.8)
            check("Card", "the idle reminder does not turn the question into 'finished'", watcher.state_of("claude", "c5") == "waiting", str(watcher.state_of("claude", "c5")))
            await hook(page, srv.base, "c5", "SessionEnd", **web)
            # 9. Approvals: a Claude Code permission request waits for a yes or no on the beaver
            async def permission(command=None, tool="Bash", tool_input=None):
                body = {"session_id": "c6", "cwd": "/Users/me/code/api", "hook_event_name": "PermissionRequest",
                        "tool_name": tool, "tool_input": tool_input or {"command": command}}
                r = await page.context.request.post(f"{srv.base}/hook/claude/permission", data=json.dumps(body),
                                                    headers={"X-Beaver-Token": SECRET, "Content-Type": "application/json"}, timeout=30000)
                return await r.text()
            allow = {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}}
            api = dict(cwd="/Users/me/code/api")
            await hook(page, srv.base, "c6", "UserPromptSubmit", **api)
            mark = len(dev.speaks)
            asked = asyncio.create_task(permission("git push origin main"))
            heard = await dev.hears("Claude Code needs you on api. It wants to run git push origin main. Say yes or no.", start=mark)
            check("Approvals", "the request is read out, saying what it would do, with the chime", bool(heard and heard["alert"]), f"{[s['text'] for s in dev.speaks[mark:]]}")
            # A long spoken line can outlast the card; then the screen is already back to the sessions, which also says it.
            shown = await dev.shows("idle", "Claude Code needs input: api", timeout=1) or await dev.shows("idle", "API needs you", timeout=CARD)
            check("Approvals", "the screen shows it needs input", shown, f"{await dev.mood()} / {await dev.caption()}")
            await dev.tap()
            await asyncio.sleep(1.5)
            check("Approvals", "a tap on the device does not approve", not asked.done())
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, "yes")
            out = await asked
            check("Approvals", "holding and saying yes approves: Claude Code gets an allow", out and json.loads(out) == allow, repr(out))
            check("Approvals", "the beaver confirms what it approved", await dev.hears("Approved: run git push origin main.", start=mark) is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            await hook(page, srv.base, "c6", "PostToolUse", tool_name="Bash", **api)
            await dev.settles()
            asked = asyncio.create_task(permission("rm -rf build"))
            await dev.hears("Claude Code needs you on api. It wants to run rm -rf build. Say yes or no.", start=mark)
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, "no")
            out = await asked
            denied = json.loads(out)["hookSpecificOutput"]["decision"] if out else {}
            check("Approvals", "saying no denies, with a reason Claude Code passes on", denied.get("behavior") == "deny" and "Busy Beaver" in denied.get("message", ""), repr(out))
            check("Approvals", "the beaver confirms what it denied", await dev.hears("Denied: run rm -rf build.", start=mark) is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            await hook(page, srv.base, "c6", "PostToolUse", tool_name="Bash", **api)
            await dev.settles()
            watch = await ctx.new_page()
            await watch.goto(f"{srv.base}/?token={SECRET}")
            asked = asyncio.create_task(permission(tool="Edit", tool_input={"file_path": "/repo/app/server.py"}))
            await watch.wait_for_selector("#approval:not([hidden])", timeout=8000)
            check("Approvals", "the Watcher page shows what it would do", (await watch.inner_text("#approval-what")) == "edit /repo/app/server.py", await watch.inner_text("#approval-what"))
            await watch.screenshot(path=str(SHOTS / "8-approval-watcher.png"))
            await watch.locator("#approve").scroll_into_view_if_needed()
            box = await watch.locator("#approve").bounding_box()
            await watch.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            await watch.mouse.down(); await watch.wait_for_timeout(500); await watch.mouse.up()
            await asyncio.sleep(0.8)
            check("Approvals", "a short press on 'Hold to approve' does not approve", not asked.done())
            await watch.mouse.down(); await watch.wait_for_timeout(1800); await watch.mouse.up()
            try:
                out = await asyncio.wait_for(asyncio.shield(asked), 10)
            except asyncio.TimeoutError:
                out = None
            check("Approvals", "holding 'Hold to approve' for 1.5 s approves", out and json.loads(out) == allow, repr(out))
            if out is None:
                await asked
            await hook(page, srv.base, "c6", "PostToolUse", tool_name="Edit", **api)
            await dev.settles()
            asked = asyncio.create_task(permission("npm publish"))
            out = await asyncio.wait_for(asked, APPROVE + 6)
            check("Approvals", "with no answer it falls back to the Mac: no decision is returned", out == "", repr(out))
            check("Approvals", "the screen then says it is waiting on the Mac", watcher.snapshot()["sessions"] and any(s["detail"] == "No answer here. It is waiting on your Mac." for s in watcher.snapshot()["sessions"]), str([s["detail"] for s in watcher.snapshot()["sessions"]]))
            await watch.wait_for_timeout(500)
            check("Approvals", "the Watcher page drops the buttons once it is over", await watch.locator("#approval").is_hidden())
            await watch.close()
            await hook(page, srv.base, "c6", "SessionEnd", **api)
            check("setup", "no errors in the device page", not dev.errors, str(dev.errors[:3]))

            # Wrong token
            page2 = await ctx.new_page()
            bad = Beaver(page2, srv.base)
            await bad.open(token="not-the-secret-000000")
            await page2.wait_for_timeout(1200)
            check("setup", "a wrong token gets no screen data", not bad.states and await bad.mood() == "no_backend", f"states={len(bad.states)} mood={await bad.mood()}")
            await page2.close()
            await ctx.close()

        # A lab with no speech-recognition key: holding must still give feedback.
        async with Server() as srv2:
            ctx = await browser.new_context(viewport={"width": 520, "height": 700}, permissions=["microphone"])
            page = await ctx.new_page()
            dev = Beaver(page, srv2.base)
            await dev.open()
            await hook(page, srv2.base, "k1", "UserPromptSubmit")
            await dev.shows("thinking", "1 working")
            mark = len(dev.speaks)
            await dev.hold_and_say(Ears(), "")
            await asyncio.sleep(3)
            said = [s["text"] for s in dev.speaks[mark:]]
            check("Answer by voice", "with no speech key, a hold is answered with a spoken explanation", any("key" in t.lower() for t in said), f"said={said}")
            check("Answer by voice", "with no speech key, the screen goes back to the sessions", await dev.shows("thinking", "1 working", timeout=15), f"{await dev.mood()} / {await dev.caption()}")
            await ctx.close()
        await browser.close()

    failed = [r for r in results if not r[2]]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed.")
    for idea, name, _, detail in failed:
        print(f"  FAIL [{idea}] {name}: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
