"""Reorder on a stand-in beaver: past orders become buttons, only a checked reorder gets an Order button.

    ./run.sh e2e-food      prints one PASS/FAIL line per check

Product rule (Dec 3): on the device DevinDash is reorder only, enforced. Four parts, each with the real lab
backend (random port, its own temporary files) and a stand-in beaver that speaks the lab firmware's side of the
protocol (hello, hold-to-talk, food_page, choose with pickup or delivery, cancel, confirm_hold). The stand-in does not
run the firmware's touch code (the 5 s undo happens on the real beaver before `choose` or `confirm_hold` is sent).
  A. a stand-in DevinDash (the repo's device protocol, checked both ways with the repo's own validator): free text
     from DevinDash never becomes buttons, and lab-only frames never reach it.
  B. The server code (server.create_app, OrderRelay, Conversation, the replay classes) patched in memory by
     the lab launcher (devindash_lab.install), playing e2e/data/devindash_replay_reorder.json: the reorder path from
     "reorder my usual lunch" to the dry-run result, and a new-food request refused with no Order button.
  C. the same, playing devindash_replay_reorder_bad.json: a cart without REORDER OF, and one with changed items, never
     reach the Order button or CONFIRM ORDER; Cancel discards them.
  D. the same, playing devindash_replay_pickup.json: the DevinDash page loads your past orders on a tap (one
     message to Devin, none while DevinDash still holds the list, Close while loading only leaves), each row with its
     method; a touch must name pickup or delivery, and only a cart that states the one you touched gets Order.
Speech is fake on both ends: the lab's "Mac voice" writes the words into the audio and DevinDash's stand-in
speech-to-text reads them back. Stand-ins replace only what would call OpenAI (speech, the front agent). No Devin, no
DoorDash, no OpenAI, no keys. Nothing here touches the live lab on port 8788, the physical beaver or the files.
"""
import os

os.environ["BEAVER_NO_DESKTOP"] = "1"  # never the real clipboard, windows or keyboard
import asyncio
import itertools
import json
import re
import socket
import sys
import tempfile
import time
import wave
from array import array
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
REPO = LAB  # DevinDash's server and its protocol live in this repo too
sys.path[:0] = [str(LAB / "backend")]
import uvicorn  # noqa: E402
import websockets  # noqa: E402
from server import valid_message  # noqa: E402  the repo's own protocol validator (read only)
from watch_serve import create_watch_app  # noqa: E402

SECRET = "food-check-" + "x" * 16
DATA = LAB / "e2e" / "data"
HEARD: list[str] = []  # what the lab's fake speech-to-text hears next
TEXT_BASE, FILLER = 20_000, 30_000  # fake speech: one sample per byte of text, the rest loud filler (no gain is added)
results: list[tuple[str, str, bool]] = []


def check(group: str, what: str, ok, detail: str = "") -> None:
    results.append((group, what, bool(ok)))
    print(f"{'PASS' if ok else 'FAIL'}  {group}: {what}" + (f"   [{detail}]" if not ok and detail else ""), flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def words_pcm(text: str, seconds: float = 1.0) -> bytes:
    samples = array("h", (TEXT_BASE + b for b in text.encode()))
    samples.extend([FILLER] * max(0, int(16_000 * seconds) - len(samples)))
    return samples.tobytes()


def pcm_words(pcm: bytes) -> str:
    samples = array("h")
    samples.frombytes(pcm[:len(pcm) - len(pcm) % 2])
    return bytes(s - TEXT_BASE for s in samples if TEXT_BASE <= s < TEXT_BASE + 256).decode(errors="replace")


async def transcribe(_pcm: bytes) -> str:
    return HEARD.pop(0) if HEARD else ""


class FakeSpeaker:
    """The lab's speaker (the Mac's `say` in real life): WAVs whose samples carry the words."""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="food-check-tts-"))

    async def synth(self, text: str) -> str:
        name = f"{abs(hash(text)) % 16**16:016x}.wav"
        with wave.open(str(self.dir / name), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16_000)
            wav.writeframes(words_pcm(text, 0.5))
        return name


class FoodRouter:
    """The routing model's stand-in: food words are food, everything else is for the agents."""

    async def route(self, text: str, *, approval_pending: bool = False, waiting: str = "") -> str:
        return "food" if re.search(r"taco|reorder|lunch|pizza", text, re.I) else "agents"


class FakeDevinDash:
    """The DevinDash server as the device sees it, playing a fixture turn by turn (one turn per thing you say)."""

    def __init__(self):
        self.port = free_port()
        self.heard: list[str] = []      # each push-to-talk turn, as its speech-to-text would read it
        self.received: list[dict] = []  # every JSON frame from the lab
        self.invalid: list = []         # frames the real server would have closed the socket on
        self.bad_out: list = []         # frames of ours the repo's validator rejects (a broken stand-in)
        self.fixture: dict = {}

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/ws?token={SECRET}"

    def load(self, name: str) -> None:
        self.fixture = json.loads((DATA / name).read_text())

    async def __aenter__(self):
        self._server = await websockets.serve(self._session, "127.0.0.1", self.port, max_size=None)
        return self

    async def __aexit__(self, *_):
        self._server.close()
        await self._server.wait_closed()

    async def _session(self, ws) -> None:
        turns = iter(self.fixture["turns"])
        ids = itertools.count(1)
        lock = asyncio.Lock()
        tasks: set[asyncio.Task] = set()
        loop = asyncio.get_running_loop()

        async def send(frame) -> None:
            if isinstance(frame, dict) and not valid_message(frame, "server_to_client"):
                self.bad_out.append(frame)
            async with lock:
                await ws.send(frame if isinstance(frame, bytes) else json.dumps(frame))

        def state(mood: str, caption: str = "", total=None, eta=None, store=None, items=(), count=0) -> dict:
            return {"type": "state", "mood": mood, "caption": caption, "items_count": count, "total": total,
                    "eta": eta, "store": store, "items": list(items), "dry_run": False}

        async def speak(text: str, source: str = "relay", alert: bool = False) -> None:
            sid = next(ids)
            await send({"type": "speak", "id": sid, "text": text, "audio_url": None, "stream": True,
                        "source": source, "alert": alert})
            await send(sid.to_bytes(4, "little") + b"\x10\x00" * 1600)
            await send({"type": "speak_end", "id": sid})

        async def play(groups: list, discarding: bool = False) -> None:
            start = loop.time()
            for group in groups:
                await asyncio.sleep(max(0.0, start + group["after"] - loop.time()))
                s = group["summary"]
                if discarding and s["kind"] != "discarded":
                    continue  # the relay says nothing while a discard is pending
                if s["kind"] == "cart":  # order.py _present_cart: the cart with its total, then hold to order
                    label = " and ".join(f"{'one' if i['quantity'] == 1 else i['quantity']} {i['name']}" for i in s["items"])
                    text = f"{label[:1].upper()}{label[1:]} from {s['store']}, ${s['total']} total, arriving in {s['eta']}. " \
                           "Hold the button to order."
                    await send(state("confirm", text, f"${s['total']}", s["eta"], s["store"],
                                     [f"{i['quantity']}× {i['name']}" for i in s["items"]],
                                     sum(i["quantity"] for i in s["items"])))
                    await speak(text, alert=True)
                elif s["kind"] == "discarded":
                    await send(state("idle"))
                else:
                    await send(state({"status": "thinking", "question": "idle", "error": "error"}[s["kind"]], s["spoken"]))
                    await speak(s["spoken"])

        def spawn(coro) -> None:
            task = asyncio.create_task(coro)
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        await send(state("idle"))
        recording: bytearray | None = None
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    if recording is None or not 640 <= len(raw) <= 6400 or len(raw) % 2:
                        self.invalid.append(f"{len(raw)} audio bytes outside a turn")
                        await ws.close(1008)
                        return
                    recording += raw
                    continue
                msg = json.loads(raw)
                self.received.append(msg)
                if not valid_message(msg, "client_to_server"):
                    self.invalid.append(msg)
                    await ws.close(1008)  # server.py _receive_frame: WebSocketException(code=1008)
                    return
                kind = msg["type"]
                if kind == "ptt_start":
                    recording = bytearray()
                elif kind == "ptt_cancel":
                    recording = None
                elif kind == "ptt_end" and recording is not None:
                    words, recording = pcm_words(bytes(recording)), None
                    self.heard.append(words)
                    await send({"type": "transcript", "turn": msg["turn"], "text": words})
                    await send(state("thinking", words))  # the relay sends your words to Devin
                    await speak("Got it, let me check with DoorDash.", source="agent")
                    spawn(play(next(turns, [])))
                elif kind == "cancel":
                    await send(state("thinking", "Discarding the cart…"))
                    spawn(play(next(turns, []), discarding=True))
        except websockets.ConnectionClosed:
            pass
        finally:
            for task in tasks:
                task.cancel()


class Lab:
    def __init__(self, devindash_url: str):
        self.port = free_port()
        self.app = create_watch_app(
            SECRET, speaker=FakeSpeaker(), transcribe=transcribe, devindash_url=devindash_url, router=FoodRouter(),
            dash_idle_exit=8, card_seconds=2.0, usage_file=None, transcripts=None, codex_index=None, state_file=None,
            v1=True)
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
        self._ws = await websockets.connect(f"ws://127.0.0.1:{self.port}/ws?token={SECRET}", max_size=None)
        await self.send({"type": "hello", "stream": True, "board": True})
        self._task = asyncio.create_task(self._read())
        return self

    async def _read(self):
        try:
            async for raw in self._ws:
                if isinstance(raw, str):
                    msg = json.loads(raw)
                    self.log.append(msg)
                    if msg.get("type") == "speak_end" and isinstance(msg.get("id"), int):
                        await self.send({"type": "speak_done", "id": msg["id"]})  # played to the end, as the firmware says
        except websockets.ConnectionClosed:
            pass

    async def __aexit__(self, *_):
        self._task.cancel()
        await self._ws.close()

    async def send(self, msg: dict) -> None:
        await self._ws.send(json.dumps(msg))

    def since(self, mark: int, kind: str) -> list[dict]:
        return [m for m in self.log[mark:] if m.get("type") == kind]

    def last(self, kind: str) -> dict | None:
        return next((m for m in reversed(self.log) if m.get("type") == kind), None)

    @property
    def card(self) -> dict | None:
        card = self.last("choice")
        return card if card and card.get("id") else None

    async def choose(self, card_id: str, index: int, method: str | None = None) -> None:
        """A touch on a card's option; on a past order, with the Pickup or Delivery the firmware's switch shows."""
        await self.send({"type": "choose", "id": card_id, "index": index, **({"method": method} if method else {})})

    async def hold(self, words: str, *, lab_hears: bool) -> None:
        """Hold and speak. `lab_hears`: the lab writes these words down (outside DevinDash, or on the food card);
        otherwise they go to DevinDash as they are, and only its speech-to-text hears them."""
        self.turn += 1
        if lab_hears:
            HEARD.append(words)
        await self.send({"type": "ptt_start", "turn": self.turn})
        pcm = words_pcm(words)
        for i in range(0, len(pcm), 3200):
            await self._ws.send(pcm[i:i + 3200])
        await self.send({"type": "ptt_end", "turn": self.turn})

    async def ask_food(self, words: str) -> dict | None:
        """A food request: hold and speak, then Send on the draft (Dec 4: a food request is a draft first).
        The draft card, or None when none came."""
        mark = len(self.log)
        await self.hold(words, lab_hears=True)
        draft = await until(lambda: next((m for m in self.log[mark:] if m.get("type") == "choice"
                                          and m.get("title") == "Your words for DevinDash"), None))
        if draft:
            await self.choose(draft["id"], draft["options"].index("Send"))
        return draft


async def until(test, timeout: float = 6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = test()
        if value:
            return value
        await asyncio.sleep(0.05)
    return None


def cards(beaver: Beaver, style: str, mark: int = 0) -> list[dict]:
    return [c for c in beaver.since(mark, "choice") if c.get("style") == style]


def first(beaver: Beaver, kind: str, mark: int, test) -> dict | None:
    return next((m for m in beaver.since(mark, kind) if test(m)), None)


# ---- Part 2: the lab launcher (backend/devindash_lab.py) on the server code, in this process.

SPEED = 6  # the replay fixture's seconds run six times faster here


class TextTranscriber:
    """The StreamingTranscriber's interface (stt_stream.py); hears the words the fake speech carries. No OpenAI."""

    def __init__(self):
        self._pcm = bytearray()

    async def start(self) -> None:
        pass

    def feed(self, pcm: bytes) -> None:
        self._pcm += pcm

    async def finish(self) -> str:
        return pcm_words(bytes(self._pcm))

    async def abort(self) -> None:
        pass


class SilentTTS:
    """The TextToSpeech's shape for the server: a short silent WAV, never OpenAI (streaming goes through the patched
    server.stream_speech below)."""
    _client, _model, _voice = None, "none", "none"

    async def synthesize(self, text: str) -> bytes:
        import io
        out = io.BytesIO()
        with wave.open(out, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16_000)
            wav.writeframes(b"\x00\x00" * 3200)
        return out.getvalue()


async def silent_stream_speech(client, text, *, model, voice):
    for _ in range(2):
        yield b"\x00\x00" * 1600


class PassThroughAgent:
    """The FrontAgent's stand-in. Its prompt passes food words to DoorDash verbatim (ask_devindash), so that is all."""

    def note_doordash(self, text: str) -> None:
        pass

    async def turn(self, user_text: str, doordash: str):
        from agent import AskDevin
        yield AskDevin(user_text)


class HisDevinDash:
    """The server as serve.py builds it (server.create_app, order.OrderRelay, conversation.Conversation, the replay
    FixtureTransport and FixtureSummarizer), after devindash_lab.install() patched it. Stand-ins only where it would
    call OpenAI: speech-to-text, text-to-speech and the front agent."""

    def __init__(self, fixture_name: str):
        import devindash_lab
        devindash_lab.install(REPO / "backend")
        import config
        import conversation
        import order
        import server
        import turns
        replay = sys.modules["tests.fixture_transport"]
        fixture = json.loads((DATA / fixture_name).read_text())
        self.orders = Path(tempfile.mkdtemp(prefix="food-check-orders-")) / "orders.jsonl"
        cfg = config.Config(devin_api_key="", devin_org_id="", devin_base_url="", devin_bot_session_id="",
                            openai_api_key=None, secret=SECRET, dry_run=True, orders_log=str(self.orders),
                            turn_quiet_seconds=0.4)
        self.transport = replay.FixtureTransport(fixture, cfg.orders_log, lambda: time.monotonic() * SPEED, loop=True)
        server.stream_speech = silent_stream_speech

        async def emit(msg: dict) -> None:
            await self.app.state.emit(msg)

        self.relay = order.OrderRelay(cfg, self.transport, replay.FixtureSummarizer(fixture),
                                      turns.TurnBuffer(quiet_seconds=cfg.turn_quiet_seconds), emit)
        self.app = server.create_app(
            self.relay, SECRET, tts=SilentTTS(), transcriber_factory=TextTranscriber,
            conversation_factory=lambda speech, relay: conversation.Conversation(PassThroughAgent(), relay, speech))
        self.port = free_port()
        self.url = f"ws://127.0.0.1:{self.port}/ws?token={SECRET}"
        self._server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning"))

    async def __aenter__(self):
        self._task = asyncio.create_task(self._server.serve())
        while not self._server.started:
            await asyncio.sleep(0.05)
        return self

    async def __aexit__(self, *_):
        self._server.should_exit = True
        await self._task

    def log_kinds(self) -> list[str]:
        return [json.loads(line).get("kind") for line in self.orders.read_text().splitlines()] if self.orders.exists() else []


async def part_a() -> None:
    """A stand-in DevinDash, no launcher: what the lab does on its own."""
    fake = FakeDevinDash()
    fake.load("devindash_tacos.json")
    async with fake, Lab(fake.url) as lab, Beaver(lab.port) as beaver:
        await until(lambda: beaver.last("board"))
        draft = await beaver.ask_food("I want tacos for lunch")
        check("A draft", "a food request is a draft first (Send, Redo, Delete); nothing reaches DevinDash before Send",
              bool(draft) and draft["question"] == "I want tacos for lunch" and draft.get("other_label") == "Redo", str(draft))
        check("A hand-off", "a food request reaches DevinDash, in the Mac's voice",
              await until(lambda: fake.heard[:1] == ["I want tacos for lunch"]), str(fake.heard))
        await until(lambda: first(beaver, "state", 0, lambda s: "in the mood" in s["caption"]))
        await beaver.hold("Something from Demo Taqueria", lab_hears=False)
        check("A hand-off", "with no card up, your voice goes straight to DevinDash as before",
              await until(lambda: fake.heard[1:2] == ["Something from Demo Taqueria"]), str(fake.heard))
        menu = await until(lambda: first(beaver, "state", 0, lambda s: s["caption"].startswith("Which taco")), 8)
        await asyncio.sleep(0.5)
        check("A reorder only", "a menu of new food in DevinDash's words (three tacos with prices) gets no buttons",
              menu and not [c for c in beaver.since(0, "choice") if c.get("id") and c.get("title") != "Your words for DevinDash"],
              str(beaver.since(0, "choice")))
        for frame in ({"type": "menu"}, {"type": "choose", "id": "food:gone", "index": 0}, {"type": "row_target", "key": "x"}):
            await beaver.send(frame)
        await asyncio.sleep(0.4)
        check("A safety", "lab-only frames (menu, choose, row_target) never reach DevinDash (its server would close the socket)",
              not fake.invalid and not any(m.get("type") in ("menu", "choose", "row_target") for m in fake.received),
              str(fake.invalid))
        check("A protocol", "every frame the stand-in sent, and every frame the lab sent it, passes the repo's validator",
              not fake.bad_out and not fake.invalid, str((fake.bad_out[:1], fake.invalid[:1])))


# ---- Parts B and C: the lab launcher (backend/devindash_lab.py) on the server code, in this process.

SPEED = 6  # the replay fixtures' seconds run six times faster here


class TextTranscriber:
    """The StreamingTranscriber's interface (stt_stream.py); hears the words the fake speech carries. No OpenAI."""

    def __init__(self):
        self._pcm = bytearray()

    async def start(self) -> None:
        pass

    def feed(self, pcm: bytes) -> None:
        self._pcm += pcm

    async def finish(self) -> str:
        return pcm_words(bytes(self._pcm))

    async def abort(self) -> None:
        pass


class SilentTTS:
    """The TextToSpeech's shape for the server: a short silent WAV, never OpenAI (streaming goes through the patched
    server.stream_speech below)."""
    _client, _model, _voice = None, "none", "none"

    async def synthesize(self, text: str) -> bytes:
        import io
        out = io.BytesIO()
        with wave.open(out, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16_000)
            wav.writeframes(b"\x00\x00" * 3200)
        return out.getvalue()


async def silent_stream_speech(client, text, *, model, voice):
    for _ in range(2):
        yield b"\x00\x00" * 1600


class PassThroughAgent:
    """The FrontAgent's stand-in. Its prompt passes food words to DoorDash verbatim (ask_devindash), so that is all."""

    def note_doordash(self, text: str) -> None:
        pass

    async def turn(self, user_text: str, doordash: str):
        from agent import AskDevin
        yield AskDevin(user_text)


class HisDevinDash:
    """The server as serve.py builds it (server.create_app, order.OrderRelay, conversation.Conversation, the replay
    FixtureTransport and FixtureSummarizer), after devindash_lab.install() patched it. Stand-ins only where it would
    call OpenAI: speech-to-text, text-to-speech and the front agent."""

    def __init__(self, fixture_name: str):
        import devindash_lab
        devindash_lab.install(REPO / "backend")
        import config
        import conversation
        import order
        import server
        import turns
        replay = sys.modules["tests.fixture_transport"]
        fixture = json.loads((DATA / fixture_name).read_text())
        self.orders = Path(tempfile.mkdtemp(prefix="food-check-orders-")) / "orders.jsonl"
        cfg = config.Config(devin_api_key="", devin_org_id="", devin_base_url="", devin_bot_session_id="",
                            openai_api_key=None, secret=SECRET, dry_run=True, orders_log=str(self.orders),
                            turn_quiet_seconds=0.4)
        self.transport = replay.FixtureTransport(fixture, cfg.orders_log, lambda: time.monotonic() * SPEED, loop=True)
        server.stream_speech = silent_stream_speech

        async def emit(msg: dict) -> None:
            await self.app.state.emit(msg)

        self.relay = order.OrderRelay(cfg, self.transport, replay.FixtureSummarizer(fixture),
                                      turns.TurnBuffer(quiet_seconds=cfg.turn_quiet_seconds), emit)
        self.app = server.create_app(
            self.relay, SECRET, tts=SilentTTS(), transcriber_factory=TextTranscriber,
            conversation_factory=lambda speech, relay: conversation.Conversation(PassThroughAgent(), relay, speech))
        self.port = free_port()
        self.url = f"ws://127.0.0.1:{self.port}/ws?token={SECRET}"
        self.close_codes: list[int] = []  # every code the server closed a socket with (1008: a frame it does not take)

        async def noting_closes(scope, receive, send):
            async def noted(message):
                if message.get("type") == "websocket.close":
                    self.close_codes.append(message.get("code", 1000))
                await send(message)
            await self.app(scope, receive, noted)

        self._server = uvicorn.Server(uvicorn.Config(noting_closes, host="127.0.0.1", port=self.port, log_level="warning"))

    async def __aenter__(self):
        self._task = asyncio.create_task(self._server.serve())
        while not self._server.started:
            await asyncio.sleep(0.05)
        return self

    async def __aexit__(self, *_):
        self._server.should_exit = True
        await self._task

    def log_kinds(self) -> list[str]:
        return [json.loads(line).get("kind") for line in self.orders.read_text().splitlines()] if self.orders.exists() else []


PAST =["Copper Spit Rotisserie", "Pho Lantern", "Leaf & Grain"]


async def back_to_agents(beaver: Beaver, mark: int, timeout: float) -> dict | None:
    return await until(lambda: first(beaver, "board", mark, lambda b: b.get("show")), timeout)


async def offered(beaver: Beaver, mark: int) -> dict | None:
    """Ask for the usual lunch; the reorder card that comes back."""
    await beaver.ask_food("Reorder my usual lunch")
    return await until(lambda: (cards(beaver, "reorder", mark) or [None])[-1], 10)


async def part_b() -> None:
    from food_options import REFUSED
    his = HisDevinDash("devindash_replay_reorder.json")
    import transport
    framed = transport.framing(True)
    check("B framing", "the framing() now says reorder only: past orders as OPTIONS, NO MATCH, never a cart from scratch",
          "Only ever reorder" in framed and "OPTIONS: 1) <restaurant>; <items with their exact customizations>; $<price>" in framed
          and "NO MATCH" in framed and "Never build a cart from scratch" in framed, framed[:200])
    check("B framing", "... and asks for ITEMS, REORDER OF and PICKUP FROM or DELIVER TO before FINAL TOTAL, still ending "
          "on your words", framed.index("ITEMS:") < framed.index("REORDER OF:") < framed.index("PICKUP FROM:")
          < framed.index("DELIVER TO:") < framed.index("On the last line of every cart message")
          and framed.endswith("Here is what I want:"))
    async with his, Lab(his.url) as lab, Beaver(lab.port) as beaver:
        await until(lambda: beaver.last("board"))
        await beaver.send({"type": "menu"})  # the control center: a lab card up when the request starts
        ask = await until(lambda: beaver.card)
        mark = len(beaver.log)
        card = await offered(beaver, mark)
        check("B hand-off", "your request reaches the relay with the reorder framing in front of it",
              his.transport.sent[:1] and "Only ever reorder" in his.transport.sent[0]
              and his.transport.sent[0].endswith("\n\nReorder my usual lunch"), str(his.transport.sent)[:100])
        check("B hand-off", "a lab card that was up is closed when the food request starts",
              ask and {"type": "choice", "id": None} in beaver.log[mark:], str(ask))
        work = first(beaver, "food", mark, lambda f: "recent lunch orders" in f["step"])
        check("B working", "the working screen gets what you asked for, Devin's latest step, the time and the phase",
              work and work["asked"] == "Reorder my usual lunch" and work["phase"] == "working", str(work))
        question = first(beaver, "state", mark, lambda s: s.get("options"))
        check("B past orders", "Devin's OPTIONS line comes out of the relay as past orders (state.options, option_items, "
              "prices, option_dates), validated by the server against the lab's copy of the schema",
              question and question["options"] == PAST and question["prices"] == ["$16.40", "$15.75", "$13.90"]
              and question["option_items"][0] == "Chicken salad, no cheese, extra onions"
              and question["option_dates"] == ["Nov 21", "Nov 14", "Nov 7"], str(question))
        check("B past orders", "an OPTIONS line with no PICKUP or DELIVERY field (older Devin replies) still parses, with "
              "no method on any row", question and question.get("option_methods") == ["", "", ""]
              and card and card.get("methods") == ["", "", "", ""], f"{question} {card}")
        check("B past orders", "... never spoken or captioned",
              question and "OPTIONS" not in question["caption"]
              and not any("OPTIONS" in s.get("text", "") for s in beaver.since(mark, "speak")))
        check("B card", "they become the reorder card: restaurant, items with customizations, price and last time per row",
              card and card["options"] == PAST + ["Not now"] and card["details"][1] == "Chicken pho, no cilantro, extra lime"
              and card["dates"][2] == "Nov 7" and card["other"] is False
              and card["question"] == "Which one should I reorder?", str(card))

        draft_mark = len(beaver.log)
        await beaver.hold("The rotisserie one", lab_hears=True)
        draft = await until(lambda: first(beaver, "choice", draft_mark, lambda c: c.get("compact")))
        check("B card", "words held over the card are a draft first (Delete, Redo, Send); nothing reaches DevinDash",
              draft and draft["question"] == "The rotisserie one" and len(his.transport.sent) == 1, str(draft))
        if draft:
            await beaver.choose(draft["id"], 0)
        await until(lambda: beaver.card and card and beaver.card["id"] == card["id"])

        await beaver.send({"type": "menu"})  # a lab-only frame while ordering: the server would close its socket on it
        if card:
            await beaver.choose(card["id"], 0, "delivery")  # no method on the row: the switch was tapped
        said = "Option 1, from Copper Spit Rotisserie, for delivery."  # short: the items come from the list (Dec 4)
        check("B reorder", "touching the rotisserie order with Delivery: the relay sends Devin exactly that past order and "
              "the method (the `menu` sent just before was kept back)",
              await until(lambda: his.transport.sent[-1:] == [said], 8), str(his.transport.sent[-1:]))
        check("B working", "after the touch the working screen says it is a delivery from that restaurant",
              await until(lambda: first(beaver, "food", mark, lambda f: f["asked"] == "Delivery from Copper Spit Rotisserie"), 6))
        cart = await until(lambda: first(beaver, "state", mark, lambda s: s["mood"] == "confirm"), 10)
        check("B reorder", "the cart is presented as a checked reorder: restaurant, date, every item with its customizations, "
              "total, delivery to its address", cart and cart.get("reorder_of") == "Copper Spit Rotisserie"
              and cart.get("reorder_ref") == "Nov 21" and cart.get("reorder_items") == ["1x Chicken salad (no cheese, extra onions)"]
              and cart["total"] == "$19.85" and cart.get("fulfillment") == "delivery" and cart.get("address") == "Home"
              and "pickup_from" not in cart and "reorder_refused" not in cart, str(cart))

        speech = await until(lambda: first(beaver, "speak", mark, lambda s: s.get("alert") and s.get("source") == "relay"
                                           and "Hold the button" in s.get("text", "")), 6)
        if speech and await until(lambda: any(m.get("type") == "speak_end" and m.get("id") == speech["id"] for m in beaver.log[mark:])):
            await asyncio.sleep(0.4)
            await beaver.send({"type": "confirm_hold", "id": speech["id"], "total": "$19.85"})
        result = await until(lambda: first(beaver, "state", mark, lambda s: s["mood"] == "ordered"), 8)
        check("B test order", "Order gives the dry-run result: the screen and the log say nothing was ordered",
              result and result["dry_run"] is True and "confirm" in his.log_kinds() and "confirm_sent" not in his.log_kinds(),
              f"{result} {his.log_kinds()}")
        back = len(beaver.log)
        check("B hand-back", "after the test result DevinDash discards the cart and the beaver is back to the agents",
              await back_to_agents(beaver, back, 25))

        # Something new: refused, no Order button, nothing to cancel.
        mark = len(beaver.log)
        await beaver.ask_food("Get me a pepperoni pizza")
        refused = await until(lambda: first(beaver, "state", mark, lambda s: s.get("reorder_refused")), 10)
        check("B new food", "a request for something new is refused by the relay (NO MATCH): only reorders",
              refused and refused["reorder_refused"] == REFUSED and refused["mood"] == "idle" and refused["total"] is None
              and "NO MATCH" not in refused["caption"], str(refused))
        note = await until(lambda: (cards(beaver, "refused", mark) or [None])[-1])
        check("B new food", "the beaver shows it with OK only: no Order button, no cart",
              note and note["question"] == REFUSED and note["options"] == ["OK"]
              and not first(beaver, "state", mark, lambda s: s["mood"] == "confirm"), str(note))
        back = len(beaver.log)
        if note:
            await beaver.choose(note["id"], 0)
        check("B new food", "OK hands the beaver back to the agents at once", await back_to_agents(beaver, back, 5))

        # A tap on the DevinDash page (Dec 4): the past orders as buttons, no words needed.
        mark = len(beaver.log)
        await beaver.send({"type": "food_open"})
        tapped = await until(lambda: (cards(beaver, "reorder", mark) or [None])[-1], 10)
        check("B tap", "a tap on the DevinDash page shows the past orders as buttons, with no words and no draft",
              bool(tapped) and tapped["options"] == PAST + ["Not now"]
              and not [c for c in beaver.since(mark, "choice") if c.get("title") == "Your words for DevinDash"], str(tapped))
        if tapped:
            back = len(beaver.log)
            await beaver.choose(tapped["id"], len(tapped["options"]) - 1)  # Not now
            check("B tap", "Not now closes it and hands the beaver back", await back_to_agents(beaver, back, 5))
    import server
    check("B protocol", "the protocol file was only read: the lab's copy is a separate object with the extra fields",
          {"options", "option_items", "reorder_of", "reorder_refused"} <= set(server._SPEC["server_to_client"]["state"])
          and "options" not in json.loads((REPO / "protocol" / "device.json").read_text())["server_to_client"]["state"])


async def part_c() -> None:
    from food_options import NOT_THE_SAME, REFUSED
    his = HisDevinDash("devindash_replay_reorder_bad.json")
    async with his, Lab(his.url) as lab, Beaver(lab.port) as beaver:
        await until(lambda: beaver.last("board"))
        for option, why, label in ((0, REFUSED, "a cart with no REORDER OF line (built from scratch)"),
                                   (1, NOT_THE_SAME, "a cart that names the right past order but changed the items (2x)")):
            mark = len(beaver.log)
            card = await offered(beaver, mark)
            if card:
                await beaver.choose(card["id"], option, "delivery")
            refused = await until(lambda: first(beaver, "state", mark, lambda s: s.get("reorder_refused")), 10)
            check("C enforced", f"{label} is refused by the relay, cart kept for Cancel",
                  refused and refused["reorder_refused"] == why and refused["total"] is not None, str(refused))
            check("C enforced", "... it is never presented: no confirm state, so no Order button and no armed hold",
                  not first(beaver, "state", mark, lambda s: s["mood"] == "confirm"))
            note = await until(lambda: (cards(beaver, "refused", mark) or [None])[-1])
            check("C enforced", "... the beaver shows why, with Cancel only", note and note["question"] == why
                  and note["options"] == ["Cancel"], str(note))
            # A hold sent anyway (an old firmware, a bug): the relay has nothing armed, nothing is ordered.
            # Aimed at the last thing the relay said (the cart's presentation, if there had been one), once played.
            relay_said = [s for s in beaver.since(mark, "speak") if s.get("source") == "relay"]
            last = relay_said[-1]["id"] if relay_said else 1_000_000_001
            await until(lambda: any(m.get("type") == "speak_end" and m.get("id") == last for m in beaver.log[mark:]), 3)
            await asyncio.sleep(0.4)
            total = next((s["total"] for s in reversed(beaver.since(mark, "state")) if s.get("total")), "$1.00")
            await beaver.send({"type": "confirm_hold", "id": last, "total": total})
            await asyncio.sleep(0.6)
            check("C enforced", "... a hold sent anyway orders nothing (the log has no confirm)",
                  not first(beaver, "state", mark, lambda s: s["mood"] == "ordered") and "confirm" not in his.log_kinds(),
                  str(his.log_kinds()))
            back = len(beaver.log)
            if note:
                await beaver.choose(note["id"], 0)
            check("C enforced", "... Cancel discards the cart and the beaver is back to the agents",
                  await back_to_agents(beaver, back, 15) and "sent" in his.log_kinds())


PICKUP_PAST = ["Brass Spit Rotisserie (12 Elm St)", "Leaf & Grain"]  # devindash_replay_pickup.json: a delivery, a pickup
PICKUP_METHODS = ["delivery", "pickup", ""]  # each row's own method, nothing on Not now


async def part_d() -> None:
    import transport
    from food_options import LIST_WORDS, NO_METHOD_LINE, NOT_SENT_METHOD, WRONG_METHOD
    his = HisDevinDash("devindash_replay_pickup.json")
    framed = transport.framing(True)
    check("D framing", "each past order on the OPTIONS line says how DoorDash fulfilled it, and only the date or that field "
          "may be left out", "$<price>; <when I last ordered it>; <PICKUP or DELIVERY> | 2) ..." in framed
          and "only the date and the PICKUP or DELIVERY field may be left out" in framed, framed[:200])
    check("D framing", "a cart states exactly one PICKUP FROM (the store's street) or DELIVER TO line, after ITEMS and "
          "REORDER OF and before FINAL TOTAL, and Devin never switches it; still ending on your words",
          "exactly one of PICKUP FROM: <restaurant> · <the store's street address> or DELIVER TO: <the saved address label"
          in framed and "never switch it yourself" in framed and "do not switch to the other one" in framed
          and framed.index("ITEMS:") < framed.index("REORDER OF:") < framed.index("PICKUP FROM:")
          < framed.index("DELIVER TO:") < framed.index("On the last line of every cart message")
          and framed.endswith("Here is what I want:"))

    # What the relay put out, and the device frames that reached it, as the server's own sockets carry them.
    emitted: list[dict] = []
    reached: list[str] = []
    emit, handle_client = his.relay.emit, his.relay.handle_client

    async def noted_emit(msg: dict) -> None:
        emitted.append(msg)
        await emit(msg)

    async def noted_client(msg: dict) -> None:
        reached.append(msg["type"])
        await handle_client(msg)

    his.relay.emit, his.relay.handle_client = noted_emit, noted_client

    def states(at: int = 0) -> list[dict]:
        return [m for m in emitted[at:] if m["type"] == "state"]

    def free() -> bool:
        """DevinDash idle with no order open: nothing in flight, no list held. The next page starts from nothing."""
        last = states()[-1:]
        return bool(last) and last[0]["mood"] == "idle" and not last[0]["relay_busy"] and "options_at" not in last[0]

    async def page(beaver: Beaver, mark: int, *, tap: bool = True) -> dict | None:
        """The reorder card once its rows can be touched. A fresh list comes up even without a tap."""
        await beaver.send({"type": "food_page", "tap": tap})
        return await until(lambda: next((c for c in reversed(cards(beaver, "reorder", mark)) if not c.get("loading")),
                                        None), 10)

    async def ended(beaver: Beaver, back: int) -> bool:
        """Back to the agents, and DevinDash done with the order (its discard answered)."""
        return bool(await back_to_agents(beaver, back, 15) and await until(free, 15))

    async def refused_with_note(beaver: Beaver, mark: int) -> tuple[dict | None, dict | None]:
        refused = await until(lambda: first(beaver, "state", mark, lambda s: s.get("reorder_refused")), 10)
        return refused, await until(lambda: (cards(beaver, "refused", mark) or [None])[-1])

    async with his, Lab(his.url) as lab, Beaver(lab.port) as beaver:
        await until(lambda: beaver.last("board"))

        # With nothing on hand, a swipe leaves the page alone. A tap asks for the list.
        mark = len(beaver.log)
        await beaver.send({"type": "food_page", "tap": False})
        await back_to_agents(beaver, mark, 5)
        check("D page", "a swipe sends no request to Devin", not his.transport.sent and not beaver.since(mark, "food"))
        card = await page(beaver, mark)
        listing = first(beaver, "food", mark, lambda f: True)
        check("D page", "a tap with no list on hand: the working screen at once, in its listing phase, and one "
              "message to Devin (your recent orders), then the card", card and listing and listing["phase"] == "listing"
              and len(his.transport.sent) == 1 and his.transport.sent[0].endswith("\n\n" + LIST_WORDS),
              f"{listing} {[s[-60:] for s in his.transport.sent]}")
        check("D page", "... each row carries how DoorDash fulfilled that past order (the switch starts there)",
              card and card["options"] == PICKUP_PAST + ["Not now"] and card["methods"] == PICKUP_METHODS, str(card))

        # Not now, then the page again: DevinDash still holds the list, so no message.
        sent = len(his.transport.sent)
        back = len(beaver.log)
        if card:
            await beaver.choose(card["id"], len(card["options"]) - 1)
        await back_to_agents(beaver, back, 5)
        mark = len(beaver.log)
        again = await page(beaver, mark, tap=False)
        await asyncio.sleep(0.5)
        check("D page", "Not now, then the page again: the same past orders at once, no message to Devin",
              again and again["options"] == PICKUP_PAST + ["Not now"] and again["methods"] == PICKUP_METHODS
              and len(his.transport.sent) == sent and not first(beaver, "food", mark, lambda f: f["phase"] == "listing"),
              f"{again} {his.transport.sent[sent:]}")

        # A touch with neither Pickup nor Delivery (an older firmware): nothing to Devin, the card comes back.
        mark = len(beaver.log)
        if again:
            await beaver.choose(again["id"], 0)
        retry = await until(lambda: (cards(beaver, "reorder", mark) or [None])[-1])
        await asyncio.sleep(0.5)
        check("D method", "a touch on a past order with no Pickup or Delivery sends nothing; the card says why, rows intact",
              retry and retry["question"] == NOT_SENT_METHOD and retry["options"] == PICKUP_PAST + ["Not now"]
              and len(his.transport.sent) == sent, str(retry))

        # Row 1 (a delivery last time) with Pickup.
        mark = len(beaver.log)
        if retry:
            await beaver.choose(retry["id"], 0, "pickup")
        said = "Option 1, from Brass Spit Rotisserie (12 Elm St), for pickup."
        check("D pickup", "row 1 with Pickup: Devin gets exactly that past order and pickup; the working screen says so",
              await until(lambda: his.transport.sent[-1:] == [said], 8)
              and first(beaver, "food", mark, lambda f: f["asked"] == "Pickup from Brass Spit Rotisserie (12 Elm St)"),
              str(his.transport.sent[-1:]))
        cart = await until(lambda: first(beaver, "state", mark, lambda s: s["mood"] == "confirm"), 10)
        check("D pickup", "the cart is a checked pickup with the store's street to pick it up from, and no delivery address",
              cart and cart.get("fulfillment") == "pickup" and cart.get("pickup_from") == "12 Elm St, Example City"
              and "address" not in cart and cart["total"] == "$18.40" and cart.get("reorder_of") == PICKUP_PAST[0], str(cart))
        speech = await until(lambda: first(beaver, "speak", mark, lambda s: s.get("alert") and s.get("source") == "relay"
                                           and "Hold the button" in s.get("text", "")), 6)
        check("D pickup", "... said as a pickup: ready in, and where, never arriving; the caption is the same words",
              speech and cart and "ready in 15 min" in speech["text"] and "Pickup at 12 Elm St, Example City." in speech["text"]
              and "arriving" not in speech["text"] and cart["caption"] == speech["text"], str(speech))
        if speech and await until(lambda: any(m.get("type") == "speak_end" and m.get("id") == speech["id"]
                                              for m in beaver.log[mark:])):
            await asyncio.sleep(0.4)
            await beaver.send({"type": "confirm_hold", "id": speech["id"], "total": "$18.40"})
        result = await until(lambda: first(beaver, "state", mark, lambda s: s["mood"] == "ordered"), 8)
        check("D pickup", "Order on the pickup cart gives the dry-run result: nothing was ordered",
              result and result["dry_run"] is True and his.log_kinds().count("confirm") == 1
              and "confirm_sent" not in his.log_kinds(), f"{result} {his.log_kinds()}")
        back = len(beaver.log)
        await beaver.send({"type": "cancel"})
        check("D pickup", "Cancel on the result: back to the agents, and DevinDash discards the cart and ends the order",
              await ended(beaver, back) and "discard" in his.transport.sent[-1].lower(), str(his.transport.sent[-1:]))

        # The page after that order ended: one request. Close while it loads only leaves; the list lands in DevinDash.
        sent, heard, at = len(his.transport.sent), len(reached), len(emitted)
        mark = len(beaver.log)
        await beaver.send({"type": "food_page", "tap": True})
        loading = await until(lambda: len(his.transport.sent) > sent
                              and first(beaver, "food", mark, lambda f: f["phase"] == "listing"), 8)
        back = len(beaver.log)
        await beaver.send({"type": "food_close"})
        gone = await back_to_agents(beaver, back, 5)
        landed = await until(lambda: any(s.get("options") for s in states(at)), 8)
        check("D close", "Close while your past orders load: back to the agents at once, no cancel and no discard reach "
              "DevinDash, and Devin's list still lands there", loading and gone and landed and "cancel" not in reached[heard:]
              and len(his.transport.sent) == sent + 1 and his.transport.sent[-1].endswith("\n\n" + LIST_WORDS),
              f"{reached[heard:]} {[s[-60:] for s in his.transport.sent[sent:]]}")
        mark = len(beaver.log)
        card = await page(beaver, mark, tap=False)
        await asyncio.sleep(0.5)
        check("D close", "... then the page again: that list on the card at once, no second message to Devin",
              card and card["methods"] == PICKUP_METHODS and len(his.transport.sent) == sent + 1, str(card))

        # Row 1 with Delivery, its own method.
        mark = len(beaver.log)
        if card:
            await beaver.choose(card["id"], 0, "delivery")
        cart = await until(lambda: first(beaver, "state", mark, lambda s: s["mood"] == "confirm"), 10)
        check("D delivery", "row 1 with Delivery: Devin gets that, and the cart is a checked delivery to Home",
              his.transport.sent[-1:] == ["Option 1, from Brass Spit Rotisserie (12 Elm St), for delivery."]
              and cart and cart.get("fulfillment") == "delivery" and cart.get("address") == "Home"
              and "pickup_from" not in cart and cart["total"] == "$24.10", f"{his.transport.sent[-1:]} {cart}")
        speech = await until(lambda: first(beaver, "speak", mark, lambda s: s.get("alert") and s.get("source") == "relay"
                                           and "Hold the button" in s.get("text", "")), 6)
        check("D delivery", "... said as a delivery: arriving in, and to where",
              speech and "arriving in 30-40 min" in speech["text"] and "Delivery to Home." in speech["text"], str(speech))
        back = len(beaver.log)
        await beaver.send({"type": "cancel"})
        check("D delivery", "Cancel on the cart: back to the agents, the cart discarded",
              await ended(beaver, back) and "discard" in his.transport.sent[-1].lower(), str(his.transport.sent[-1:]))

        # Row 2 with Delivery, and Devin's cart says PICKUP FROM.
        mark = len(beaver.log)
        card = await page(beaver, mark)
        if card:
            await beaver.choose(card["id"], 1, "delivery")
        why = WRONG_METHOD.format(cart="pickup", chosen="delivery")
        refused, note = await refused_with_note(beaver, mark)
        check("D wrong method", "row 2 with Delivery, and the cart says pickup: refused by the relay, never presented (no "
              "Order button), and the beaver shows why with Cancel only", refused and refused["reorder_refused"] == why
              and refused["total"] is not None and "fulfillment" not in refused
              and not first(beaver, "state", mark, lambda s: s["mood"] == "confirm")
              and note and note["question"] == why and note["options"] == ["Cancel"], f"{refused} {note}")
        confirms = his.log_kinds().count("confirm")
        relay_said = [s for s in beaver.since(mark, "speak") if s.get("source") == "relay"]
        last = relay_said[-1]["id"] if relay_said else 1_000_000_001
        await until(lambda: any(m.get("type") == "speak_end" and m.get("id") == last for m in beaver.log[mark:]), 3)
        await asyncio.sleep(0.4)
        await beaver.send({"type": "confirm_hold", "id": last, "total": (refused or {}).get("total") or "$14.60"})
        await asyncio.sleep(0.6)
        check("D wrong method", "... a hold sent anyway orders nothing",
              not first(beaver, "state", mark, lambda s: s["mood"] == "ordered") and his.log_kinds().count("confirm") == confirms,
              str(his.log_kinds()))
        back = len(beaver.log)
        if note:
            await beaver.choose(note["id"], 0)
        check("D wrong method", "... Cancel discards the cart and the beaver is back to the agents",
              await ended(beaver, back) and "discard" in his.transport.sent[-1].lower(), str(his.transport.sent[-1:]))

        # A cart with both method lines (a touch), and one with none (your own words, naming pickup).
        for label, pick in (("both a PICKUP FROM and a DELIVER TO line (row 2 with Pickup)", (1, "pickup")),
                            ("no PICKUP FROM or DELIVER TO line (your words: pickup from Leaf & Grain)",
                             "The Leaf & Grain one, for pickup.")):
            mark = len(beaver.log)
            card = await page(beaver, mark)
            if card and isinstance(pick, tuple):
                await beaver.choose(card["id"], *pick)
            elif card:
                draft_mark = len(beaver.log)
                await beaver.hold(pick, lab_hears=True)
                draft = await until(lambda: first(beaver, "choice", draft_mark, lambda c: c.get("compact")))
                if draft:
                    await beaver.choose(draft["id"], 1)  # Send
            refused, note = await refused_with_note(beaver, mark)
            check("D no method line", f"a cart with {label} is refused, with Cancel only",
                  refused and refused["reorder_refused"] == NO_METHOD_LINE and "fulfillment" not in refused
                  and not first(beaver, "state", mark, lambda s: s["mood"] == "confirm")
                  and note and note["question"] == NO_METHOD_LINE and note["options"] == ["Cancel"]
                  and (isinstance(pick, tuple) or pick in his.transport.sent), f"{refused} {note}")
            back = len(beaver.log)
            if note:
                await beaver.choose(note["id"], 0)
            await ended(beaver, back)

        check("D protocol", "no socket closed for a frame DevinDash does not take (1008): food_page, food_close and a touch "
              "with its method stay in the lab", 1008 not in his.close_codes, str(his.close_codes))
        offers = [s for s in states() if s.get("options")]
        check("D protocol", "every DevinDash state says whether it is busy; every list carries each order's method and when "
              "Devin sent it; pickup or delivery only on a checked cart, both seen",
              all(isinstance(s.get("relay_busy"), bool) for s in states()) and offers
              and all(s.get("option_methods") == PICKUP_METHODS[:2] and isinstance(s.get("options_at"), int) for s in offers)
              and all(s["total"] is not None and "reorder_refused" not in s for s in states() if "fulfillment" in s)
              and {s.get("fulfillment") for s in states()} >= {"pickup", "delivery"}, str(offers[:1]))


async def main() -> int:
    await part_a()
    await part_b()  # parts B to D patch the modules in this process: after part A, which checks the plain protocol
    await part_c()
    await part_d()
    failed = [r for r in results if not r[2]]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed.", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
