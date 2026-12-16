"""BeaverCore: session tracking, mood, focus queue, interaction rules.

Emits two event kinds to subscribers:
  ("speak", {"text": str})           — something to say out loud
  ("state", {protocol state msg})    — full UI state on every change
Milestone 1 prints speaks to the console; the WS hub broadcasts them later.
"""
import asyncio
import json
import logging
import time
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from config import Config
from devin import DevinClient, SessionInfo
from llm import LLM

log = logging.getLogger("beaver.core")

STATE_ORDER = {"waiting": 0, "error": 1, "working": 2, "finished": 3}
WORDS = {1: "One", 2: "Two", 3: "Three", 4: "Four"}
_NUMWORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 10: "ten"}

Emit = Callable[[str, dict], Awaitable[None]]


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def _fmt(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60}m {s % 60:02d}s"


@dataclass
class Tracked:
    session_id: str
    devin_id: str
    url: str
    title: str
    nickname: str = ""
    tag: str = ""
    state: str = "working"
    error_reason: str = ""
    error_code: str = ""
    waiting_since: float | None = None
    parked: bool = False
    question: str = ""
    mode: str = "voice"
    reason: str = ""
    question_event_id: str | None = None
    answered: bool = False
    eyes_opened: bool = False
    pr_number: str | None = None

    def wait_seconds(self) -> float:
        return (time.monotonic() - self.waiting_since) if self.waiting_since else 0.0


class BeaverCore:
    def __init__(self, cfg: Config, devin, llm: LLM, emit: Emit):
        self.cfg = cfg
        self.devin = devin
        self.llm = llm
        self.emit = emit
        self.sessions: dict[str, Tracked] = {}
        self.focus: str | None = None
        self.overlay: str | None = None  # listening | sending | celebrating
        self.warned_stage = 0
        self.all_done_announced = False
        self.caption_override: tuple[str, float] | None = None
        self.last_spoken = ""
        self._speak_q: asyncio.Queue[str] = asyncio.Queue()
        self._speak_task: asyncio.Task | None = None
        self._celebrate_until = 0.0
        self._last_sig = ""
        self._started_announced = False

    # ---------- speech ----------
    async def start(self):
        self._speak_task = asyncio.create_task(self._speak_pump())

    async def _speak_pump(self):
        while True:
            text = await self._speak_q.get()
            self.last_spoken = text
            await self.emit("speak", {"text": text})

    def say(self, text: str):
        """Queue behind anything already being said."""
        self._speak_q.put_nowait(text)

    def say_now(self, text: str):
        """Interrupt: drop queued speech, say this next."""
        while not self._speak_q.empty():
            try:
                self._speak_q.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._speak_q.put_nowait(text)

    # ---------- helpers ----------
    def waiting(self) -> list[Tracked]:
        return [s for s in self.sessions.values() if s.state == "waiting" and not s.answered]

    def by_state(self, state: str) -> list[Tracked]:
        return [s for s in self.sessions.values() if s.state == state]

    def focused(self) -> Tracked | None:
        return self.sessions.get(self.focus) if self.focus else None

    def next_waiting(self) -> Tracked | None:
        """Never-parked first, then longest wait."""
        w = self.waiting()
        w.sort(key=lambda s: (s.parked, -s.wait_seconds()))
        return w[0] if w else None

    def mood(self) -> str:
        if not self.sessions:
            return "idle"
        if self.waiting():
            return "waiting"
        for st in ("error", "working"):
            if self.by_state(st):
                return st
        return "finished"

    def stage(self) -> int:
        m = max((s.wait_seconds() for s in self.waiting()), default=0)
        if m >= self.cfg.stage3_seconds:
            return 3
        if m >= self.cfg.stage2_seconds:
            return 2
        return 1 if self.waiting() else 0

    def _record_wait(self, s: Tracked):
        if s.waiting_since is None:
            return
        row = {
            "session_id": s.session_id,
            "nickname": s.nickname,
            "seconds_waited": round(s.wait_seconds(), 1),
            "parked": s.parked,
        }
        try:
            with open(self.cfg.waits_file, "a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError as e:
            log.warning("waits.jsonl: %s", e)
        s.waiting_since = None
        s.parked = False

    # ---------- polling ----------
    async def poll_once(self):
        api = await self.devin.list_sessions()
        by_id = {
            s.session_id: s
            for s in api
            if s.session_id not in self.cfg.exclude_session_ids
        }

        # 1. refresh tracked sessions, detect transitions
        for sid, tr in list(self.sessions.items()):
            info = by_id.get(sid)
            if info is None:
                self._drop(sid, "left the session list")
                continue
            await self._refresh(tr, info)

        # 2. reselect up to max_sessions: running beaver-tagged first,
        #    else most recent running; already-tracked fill leftovers.
        running = [s for s in by_id.values() if s.state in ("working", "waiting")]
        tagged = [s for s in running if self.cfg.beaver_tag in s.tags]
        pool = tagged or sorted(running, key=lambda s: s.updated_at, reverse=True)
        keep: list[str] = []
        for s in pool:
            if len(keep) >= self.cfg.max_sessions:
                break
            keep.append(s.session_id)
        for sid in self.sessions:
            if len(keep) >= self.cfg.max_sessions:
                break
            if sid not in keep:
                keep.append(sid)
        for sid in list(self.sessions):
            if sid not in keep:
                self._drop(sid, "bumped from tracking")

        # 3. adopt new sessions
        for sid in keep:
            if sid not in self.sessions and sid in by_id:
                await self._adopt(by_id[sid])

        if self.sessions and not self._started_announced:
            self._started_announced = True
            n = len(self.sessions)
            self.say_now(
                f"{WORDS.get(n, str(n))} Devin session{'s are' if n != 1 else ' is'} "
                "running. I'll tell you when one needs you."
            )
        if not self.sessions:
            self._started_announced = False
            self.all_done_announced = False
            self.focus = None

        # 4. stage reminders on the longest current wait
        if not self.waiting():
            self.warned_stage = 0
        else:
            st = self.stage()
            if st > self.warned_stage:
                self.warned_stage = st
                worst = max(self.waiting(), key=lambda s: s.wait_seconds())
                threshold = self.cfg.stage2_seconds if st == 2 else self.cfg.stage3_seconds
                mins = threshold / 60
                how_long = (
                    f"{_NUMWORDS.get(int(mins), str(int(mins)))} minutes"
                    if mins >= 1 and mins == int(mins)
                    else f"{int(threshold)} seconds"
                )
                if st == 2:
                    self.say(f"{_cap(worst.nickname)} has been blocked for {how_long}. The dam is leaking.")
                elif st >= 3:
                    self.say(f"{_cap(worst.nickname)} has been stuck for {how_long}. The dam is flooding. Please answer.")

        # 5. celebration overlay expiry
        if self.overlay == "celebrating" and time.monotonic() > self._celebrate_until:
            self.overlay = None

        await self._emit_state()

    async def _adopt(self, info: SessionInfo):
        tr = Tracked(
            session_id=info.session_id,
            devin_id=info.devin_id,
            url=info.url,
            title=info.title,
            state=info.state,
            error_reason=info.error_reason,
            pr_number=info.pr_number,
        )
        names = await self.llm.nickname(info.title)
        tr.nickname, tr.tag = names["nickname"], names["tag"]
        self.sessions[tr.session_id] = tr
        log.info("new session %s → %s [%s] (%s)", tr.session_id, tr.nickname, tr.tag, tr.title)
        if tr.state == "waiting":
            await self._became_waiting(tr)

    async def _refresh(self, tr: Tracked, info: SessionInfo):
        new = info.state
        tr.url = info.url or tr.url
        tr.pr_number = info.pr_number or tr.pr_number
        old = tr.state

        if tr.answered:
            # We sent an answer; wait for the API to catch up, and watch for
            # a genuinely new question (different Devin message).
            if new == "waiting":
                latest = await self.devin.latest_devin_message(tr.session_id)
                if latest and latest.get("event_id") != tr.question_event_id:
                    tr.answered = False
                    tr.state = "waiting"
                    await self._became_waiting(tr)  # new question, fresh clock
                return  # still digesting our answer, or just re-asked
            tr.answered = False

        if new == old:
            return
        prev_wait = tr.waiting_since
        tr.state = new
        tr.error_reason = info.error_reason
        tr.error_code = (info.status_detail or info.status).replace("_", " ")
        log.info("%s: %s → %s", tr.nickname, old, new)

        if old == "waiting" and prev_wait is not None:
            self._record_wait(tr)
            if self.focus == tr.session_id:
                self.focus = None

        if new == "waiting":
            await self._became_waiting(tr)
        elif new == "finished":
            self._celebrate_until = time.monotonic() + 3
            self.overlay = "celebrating"
            pr = f" Pull request {tr.pr_number} is ready." if tr.pr_number else ""
            self.say(f"{_cap(tr.nickname)} is done.{pr}")
            if self.sessions and all(s.state == "finished" for s in self.sessions.values()):
                if not self.all_done_announced:
                    self.all_done_announced = True
                    n = len(self.sessions)
                    self.say(
                        f"That's everything. All {WORDS.get(n, str(n)).lower()} "
                        "pull requests are ready for review."
                    )
        elif new == "error":
            others = " The others are still working." if self.by_state("working") else ""
            self.say_now(f"{_cap(tr.nickname)} stopped: {tr.error_reason}.{others}")

    async def _became_waiting(self, tr: Tracked):
        tr.waiting_since = time.monotonic()
        tr.parked = False
        try:
            latest = await self.devin.latest_devin_message(tr.session_id)
            msg_text = latest["message"] if latest else tr.title
            tr.question_event_id = latest.get("event_id") if latest else None
            c = await self.llm.condense(tr.title, msg_text)
            tr.question, tr.mode, tr.reason = c["question"], c["mode"], c["reason"]
        except Exception as e:
            log.warning("condense failed for %s: %s", tr.nickname, e)
            tr.question = "It needs your input — check the session on your laptop."
            tr.mode, tr.reason = "voice", ""
        log.info("%s waiting → q=%r mode=%s", tr.nickname, tr.question, tr.mode)

        f = self.focused()
        if f and f is not tr and f.state == "waiting" and not f.answered:
            log.info("queued %s behind %s — no interruption", tr.nickname, f.nickname)
            return
        self.focus = tr.session_id
        self._ask(tr)

    def _open_eyes(self, tr: Tracked):
        if tr.eyes_opened or not self.cfg.open_browser:
            return
        tr.eyes_opened = True
        try:
            webbrowser.open(tr.url)
        except Exception as e:
            log.warning("open browser: %s", e)

    def _ask(self, tr: Tracked):
        if tr.mode == "eyes":
            self._open_eyes(tr)
            reason = f" {_cap(tr.reason.rstrip('.'))}." if tr.reason else ""
            self.say_now(f"{_cap(tr.nickname)} needs your eyes.{reason} I've opened it on your laptop.")
        else:
            self.say_now(f"{_cap(tr.nickname)} needs you. {tr.question}")

    def _drop(self, sid: str, why: str):
        tr = self.sessions.pop(sid, None)
        if not tr:
            return
        log.info("dropped %s (%s)", tr.nickname or sid, why)
        self._record_wait(tr)
        if self.focus == sid:
            self.focus = None

    # ---------- input ----------
    async def handle_transcript(self, text: str):
        text = text.strip()
        if not text:
            self.say_now("Sorry, I didn't catch that. Say it again?")
            return
        self.caption_override = (f"“{text}”", time.monotonic() + 4)
        self.overlay = "listening"
        await self._emit_state()

        f = self.focused()
        ctx = [
            {"id": s.session_id, "nickname": s.nickname, "state": s.state}
            for s in self.sessions.values()
        ]
        c = await self.llm.classify(
            text,
            ctx,
            self.focus if f and f.state == "waiting" and not f.answered else None,
            f.question if f and f.state == "waiting" and not f.answered else "",
        )
        intent, sid = c["intent"], c.get("session_id")
        self.overlay = None
        log.info("utterance %r → %s (%s)", text, intent, sid or "-")

        if intent == "answer":
            await self._answer(f, text)
        elif intent == "skip":
            await self._skip(f)
        elif intent == "go_to":
            tr = self.sessions.get(sid) if sid else None
            if tr:
                await self._go_to(tr)
            else:
                self.say_now("I couldn't tell which session you meant. Say the tag or nickname?")
        elif intent == "status":
            await self._roll_call()
        elif intent == "repeat":
            await self._repeat()
        else:
            self.say_now("Sorry, I didn't catch that. Say it again?")
        await self._emit_state()

    async def _answer(self, f: Tracked | None, text: str):
        if not f or f.state != "waiting" or f.answered:
            self.say_now("Nothing is waiting for an answer right now.")
            return
        self.overlay = "sending"
        await self._emit_state()
        try:
            await self.devin.send_message(f.session_id, text)
        except Exception as e:
            self.overlay = None
            log.warning("send failed: %s", e)
            self.say_now("I couldn't reach Devin. Try again?")
            return
        log.info("sent to %s: %r", f.nickname, text)
        self._record_wait(f)
        f.answered = True
        self.overlay = None
        nxt = self.next_waiting()
        if nxt:
            self.focus = nxt.session_id
            nxt.parked = False
            if nxt.mode == "eyes":
                nxt.eyes_opened = False
                self._open_eyes(nxt)
                self.say_now(f"Got it, I've told Devin. Next, {nxt.nickname} needs your eyes.")
            else:
                self.say_now(f"Got it, I've told Devin. Next, {nxt.nickname}: {nxt.question}")
        else:
            self.focus = None
            self.say_now("Got it, I've told Devin. Nothing else needs you.")

    async def _skip(self, f: Tracked | None):
        if not f or f.state != "waiting" or f.answered:
            self.say_now("Nothing is waiting to skip.")
            return
        f.parked = True
        nxt = self.next_waiting()
        if nxt and nxt is not f:
            self.focus = nxt.session_id
            self.say_now(f"OK, I'll come back to {f.nickname}. {_cap(nxt.nickname)}: {nxt.question}")
        else:
            self.focus = None
            self.say_now(f"OK, parked. {_cap(f.nickname)} is still blocked, so I'll remind you soon.")

    async def _go_to(self, tr: Tracked):
        self.focus = tr.session_id
        if tr.state == "waiting" and not tr.answered:
            tr.parked = False
            tr.eyes_opened = False  # explicit ask → reopen browser for eyes mode
            self._ask(tr)
        elif tr.state == "working":
            line = "is still working on it"
            try:
                latest = await self.devin.latest_devin_message(tr.session_id)
                if latest:
                    line = await self.llm.status_line(tr.title, latest["message"])
            except Exception as e:
                log.warning("status fetch: %s", e)
            self.say_now(f"{_cap(tr.nickname)} {line}. It doesn't need you.")
        elif tr.state == "finished":
            pr = f" Pull request {tr.pr_number} is ready for review." if tr.pr_number else ""
            self.say_now(f"{_cap(tr.nickname)} is done.{pr}")
        else:
            self.say_now(f"{_cap(tr.nickname)} is paused because {tr.error_reason}. Nothing is lost.")

    async def _repeat(self):
        f = self.focused()
        if f and f.state == "waiting" and not f.answered:
            self._ask(f)
        elif self.last_spoken:
            self.say_now(self.last_spoken)
        else:
            self.say_now("There's nothing to repeat.")

    async def _roll_call(self):
        async def one(s: Tracked) -> str:
            if s.state == "working":
                try:
                    latest = await self.devin.latest_devin_message(s.session_id)
                    if latest:
                        return f"{_cap(s.nickname)} {await self.llm.status_line(s.title, latest['message'])}."
                except Exception:
                    pass
                return f"{_cap(s.nickname)} is working."
            if s.state == "waiting":
                return f"{_cap(s.nickname)} needs you."
            if s.state == "finished":
                return f"{_cap(s.nickname)} is done."
            return f"{_cap(s.nickname)} is stuck."

        if not self.sessions:
            self.say_now("Nothing's running. Start a Devin session and I'll keep watch.")
            return
        parts = await asyncio.gather(*(one(s) for s in self.sessions.values()))
        n = len(self.sessions)
        tail = "" if self.waiting() else " Nobody needs you."
        self.say_now(f"{WORDS.get(n, str(n))} sessions. {' '.join(parts)}{tail}")

    async def handle_tap(self):
        m = self.mood()
        if m == "idle":
            self.say_now("Nothing's running. Start a Devin session and I'll keep watch.")
        elif m == "waiting":
            f = self.focused()
            if not f or f.state != "waiting" or f.answered:
                f = self.next_waiting()
                if f:
                    self.focus = f.session_id
            if f:
                self.say_now(f"{_cap(f.nickname)} is asking: {f.question if f.mode == 'voice' else 'it needs your eyes on the laptop.'}")
        elif m == "finished":
            n = len(self.sessions)
            self.say_now(f"All {WORDS.get(n, str(n)).lower()} pull requests are open. I'm going back to sleep.")
        else:
            await self._roll_call()
        await self._emit_state()

    async def handle_tag_tap(self, sid: str):
        tr = self.sessions.get(sid)
        if tr:
            await self._go_to(tr)
            await self._emit_state()

    # ---------- state payload ----------
    def state_payload(self) -> dict:
        cap, now = "zzz", time.monotonic()
        if self.caption_override and now < self.caption_override[1]:
            cap = self.caption_override[0]
        elif self.overlay == "listening":
            cap = "Listening…"
        elif self.overlay == "sending":
            cap = "Telling Devin…"
        else:
            m = self.mood()
            if m == "waiting":
                f = self.focused()
                if f and f.state == "waiting":
                    cap = f"{f.tag}: " + ("needs eyes " if f.mode == "eyes" else "waiting ") + _fmt(f.wait_seconds())
                else:
                    cap = f"{len(self.waiting())} waiting. Tap to hear"
            elif m == "error":
                e = self.by_state("error")[0]
                cap = f"{e.tag}: {e.error_code or 'stuck'}"
            elif m == "working":
                w = self.by_state("working")[0]
                cap = f"{w.tag}: working…"
            elif m == "finished":
                cap = f"All done: {len(self.sessions)} PRs ready"

        overlay = self.overlay
        if overlay == "celebrating" and time.monotonic() > self._celebrate_until:
            overlay = None

        return {
            "type": "state",
            "mood": self.mood(),
            "stage": self.stage(),
            "overlay": overlay,
            "caption": cap,
            "need_count": len(self.waiting()),
            "sessions": [
                {
                    "id": s.session_id,
                    "tag": s.tag,
                    "state": "working" if s.state == "waiting" and s.answered else s.state,
                    "focused": s.session_id == self.focus,
                }
                for s in self.sessions.values()
            ],
        }

    async def _emit_state(self):
        p = self.state_payload()
        sig = json.dumps(p, sort_keys=True)
        if sig != self._last_sig:
            self._last_sig = sig
            await self.emit("state", p)

    async def poll_loop(self):
        while True:
            try:
                await self.poll_once()
            except Exception:
                log.exception("poll failed")
            await asyncio.sleep(self.cfg.poll_seconds)
