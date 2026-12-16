"""Authenticated HTTP and WebSocket endpoints for the device relay."""
import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from hmac import compare_digest, digest
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect, WebSocketException
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from cli import timer
from speech import SAMPLE_RATE, SAMPLE_WIDTH
from tts_stream import stream_speech

if TYPE_CHECKING:
    from conversation import Conversation, SpeechOut
    from order import OrderRelay
    from speech import SpeechToText, TextToSpeech
    from stt_stream import StreamingTranscriber


log = logging.getLogger("beaver.server")
timing_log = logging.getLogger("beaver.timing")
_ROOT = Path(__file__).resolve().parents[1]
_SPEC = json.loads(
    (_ROOT / "protocol" / "device.json").read_text(encoding="utf-8")
)
_TYPES = {"string": str, "integer": int, "boolean": bool, "null": type(None), "array": list}
_MAX_PCM_BYTES = 15 * SAMPLE_RATE * SAMPLE_WIDTH
_PCM_BYTES_PER_MS = SAMPLE_RATE * SAMPLE_WIDTH // 1000
_TTS_FILENAME = re.compile(r"[1-9][0-9]*\.wav")
_TTS_TTL_SECONDS = 300
_STATIC_COOKIE_LABEL = b"busy-beaver:static-cookie:v1"


@dataclass(frozen=True)
class _RelaySpeech:
    id: int
    generation: int
    is_cart: bool


@dataclass
class _Playback:
    task: asyncio.Task | None = None
    listeners: set[WebSocket] = field(default_factory=set)
    legacy_text: set[WebSocket] = field(default_factory=set)
    reported: bool = False
    timeout: asyncio.TimerHandle | None = None


@asynccontextmanager
async def _prefetch(chunks: AsyncGenerator[bytes, None]) -> AsyncIterator[AsyncIterator[bytes]]:
    buffer: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def fill() -> Exception | None:
        try:
            async for chunk in chunks:
                buffer.put_nowait(chunk)
        except Exception as exc:
            return exc
        finally:
            buffer.put_nowait(None)
        return None

    async def drain():
        while (chunk := await buffer.get()) is not None:
            yield chunk
        if error := await producer:
            raise error

    async with aclosing(chunks), aclosing(drain()) as buffered, asyncio.TaskGroup() as group:
        producer = group.create_task(fill())
        try:
            yield buffered
        finally:
            producer.cancel()


def valid_message(msg: object, direction: str) -> bool:
    if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
        return False
    fields = _SPEC[direction].get(msg["type"])
    if fields is None or msg.keys() - fields.keys():
        return False
    for name, rules in fields.items():
        if name not in msg:
            if rules.get("optional"):
                continue
            return False
        value = msg[name]
        if "const" in rules and value != rules["const"]:
            return False
        if "enum" in rules and value not in rules["enum"]:
            return False
        if "type" in rules and all(type(value) is not _TYPES[t] for t in rules["type"]):
            return False
        if "minimum" in rules and value < rules["minimum"]:
            return False
        if "maximum" in rules and value > rules["maximum"]:
            return False
        if "pattern" in rules and value is not None and not re.fullmatch(rules["pattern"], value):
            return False
        if "maxItems" in rules and len(value) > rules["maxItems"]:
            return False
        if "items" in rules and any(
            all(type(item) is not _TYPES[t] for t in rules["items"]["type"]) for item in value
        ):
            return False
    if msg["type"] == "speak" and "stream" in msg:
        return msg["audio_url"] is None and {"source", "alert"} <= msg.keys() and 0 <= msg["id"] < 2**32
    return True


async def _receive_frame(ws: WebSocket) -> dict | bytes:
    event = await ws.receive()
    if event["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(event["code"])
    if event.get("bytes") is not None:
        return event["bytes"]
    try:
        msg = json.loads(event["text"])
    except (json.JSONDecodeError, KeyError) as exc:
        raise WebSocketException(code=1008) from exc
    if not valid_message(msg, "client_to_server"):
        raise WebSocketException(code=1008)
    return msg


def create_app(
    relay: "OrderRelay",
    secret: str | None,
    *,
    stt: "SpeechToText | None" = None,
    tts: "TextToSpeech | None" = None,
    conversation_factory: "Callable[[SpeechOut, OrderRelay], Conversation] | None" = None,
    transcriber_factory: "Callable[[], StreamingTranscriber] | None" = None,
    web_dir: Path = _ROOT / "web",
) -> FastAPI:
    """Expose app.state.emit for the callback passed to OrderRelay."""

    audio_dir: Path | None = None
    audio_files: dict[str, tuple[int | None, float]] = {}
    background: asyncio.TaskGroup | None = None
    tasks: set[asyncio.Task[None]] = set()

    def schedule(coro: Coroutine) -> asyncio.Task:
        task = background.create_task(coro) if background else asyncio.create_task(coro)
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    def expire_audio() -> None:
        if audio_dir is None:
            return
        current = cart_speech["audio_url"] if cart_speech is not None else None
        now = relay.clock()
        for filename, (generation, expires) in tuple(audio_files.items()):
            if generation not in (None, relay.speech_generation) or (now >= expires and current != f"/tts/{filename}"):
                (audio_dir / filename).unlink(missing_ok=True)
                del audio_files[filename]

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal audio_dir, background
        with TemporaryDirectory(prefix="busy-beaver-tts-") as directory:
            audio_dir = Path(directory)
            try:
                async with asyncio.TaskGroup() as background:
                    replies = background.create_task(relay.run_replies())
                    ticker = background.create_task(timer(relay, cleanup=expire_audio))
                    try:
                        yield
                    finally:
                        replies.cancel()
                        ticker.cancel()
                        for entry in playback.values():
                            if entry.timeout:
                                entry.timeout.cancel()
                        playback.clear()
                        for task in tasks:
                            task.cancel()
            finally:
                background = None
                audio_dir = None
                audio_files.clear()

    app = FastAPI(
        title="busy-beaver backend", lifespan=lifespan, docs_url=None, redoc_url=None,
        openapi_url=None,
    )
    clients: dict[WebSocket, int | None] = {}
    streaming: set[WebSocket] = set()
    holding: set[WebSocket] = set()
    sending = asyncio.Lock()
    last_state: dict | None = None
    cart_speech: dict | None = None
    latest: _RelaySpeech | None = None
    secret_bytes = secret.encode() if secret else b""
    static_cookie = digest(secret_bytes, _STATIC_COOKIE_LABEL, "sha256").hex()

    def authenticated(token: str) -> bool:
        return bool(secret_bytes) and compare_digest(token.encode(), secret_bytes)

    @app.middleware("http")
    async def check_http_token(request: Request, call_next):
        # A browser can't send a header on first navigation, so the page is opened as
        # /?token=<secret>; that request sets a strict cookie the page's assets then carry.
        # The query token and cookie only open the static page: /audio and /tts still need
        # the header, so another page on the same site can't drive the relay with the cookie.
        route = request.url.path.split("/", 2)[1]
        static_get = request.method == "GET" and route not in {"audio", "tts", "ws"}
        header_authenticated = authenticated(request.headers.get("X-Beaver-Token", ""))
        query_authenticated = static_get and authenticated(request.query_params.get("token", ""))
        cookie_authenticated = static_get and bool(secret_bytes) and compare_digest(
            request.cookies.get("beaver_token", "").encode(), static_cookie.encode()
        )
        if not (header_authenticated or query_authenticated or cookie_authenticated):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        response = await call_next(request)
        if query_authenticated and response.status_code < 400:
            response.set_cookie("beaver_token", static_cookie, httponly=True, samesite="strict")
        return response

    def current(origin: _RelaySpeech | None) -> bool:
        return origin is None or (
            origin == latest and origin.generation == relay.speech_generation
            and (not origin.is_cart or origin.id == relay.presentation_id)
        )

    def current_cart(speak_id: int | None) -> bool:
        if speak_id is None or speak_id != relay.presentation_id:
            return False
        return conversation is None or (
            latest is not None and latest.is_cart and latest.id == speak_id and current(latest)
        )

    def validate(msg: dict) -> None:
        if not valid_message(msg, "server_to_client"):
            raise ValueError("Invalid server-to-client device message")

    async def send(ws: WebSocket, frame: dict | bytes) -> bool:
        try:
            if isinstance(frame, bytes):
                await ws.send_bytes(frame)
            else:
                await ws.send_json(frame)
            return True
        except (WebSocketDisconnect, OSError, RuntimeError):
            clients.pop(ws, None)
            return False

    # IDs remain pending after synthesis until playback finishes or is cancelled.
    playback: dict[int, _Playback] = {}

    def report_finished(speak_id: int, entry: _Playback) -> asyncio.Task | None:
        if not entry.reported:
            entry.reported = True
            if entry.timeout:
                entry.timeout.cancel()
                entry.timeout = None
            return schedule(conversation.on_speech_finished(speak_id))
        return None

    def release_if_idle(speak_id: int) -> None:
        entry = playback.get(speak_id)
        if entry and entry.task is None and not entry.listeners:
            report_finished(speak_id, entry)
            # A device also queues text-only speech when WAV synthesis fails.
            if not entry.legacy_text:
                del playback[speak_id]

    def drop_playback(ws: WebSocket) -> list[int]:
        ids = [
            speak_id for speak_id, entry in playback.items()
            if ws in entry.listeners or ws in entry.legacy_text
        ]
        for speak_id in ids:
            playback[speak_id].listeners.discard(ws)
            playback[speak_id].legacy_text.discard(ws)
            release_if_idle(speak_id)
        return ids

    async def cancel_playback(ids: tuple[int, ...]) -> None:
        nonlocal cart_speech
        # Revoke deliveries before a socket send can yield to an incoming hold.
        cancelled = {speak_id: playback.pop(speak_id) for speak_id in ids}
        for ws, armed in clients.items():
            if armed in cancelled:
                clients[ws] = None
        if cart_speech and cart_speech["id"] in cancelled:
            cart_speech = None
        for speak_id, entry in cancelled.items():
            if entry.task:
                entry.task.cancel()
            report_finished(speak_id, entry)
        async with sending:
            for speak_id, entry in cancelled.items():
                msg = {"type": "speak_cancel", "id": speak_id}
                validate(msg)
                for ws in clients.keys() & (streaming | entry.listeners | entry.legacy_text):
                    await send(ws, msg)

    async def broadcast(msg: dict, origin: _RelaySpeech | None = None, audio: bytes | None = None) -> None:
        nonlocal last_state, cart_speech
        async with sending:
            speech = msg["type"] == "speak"
            if not current(origin) or (speech and conversation is not None and msg["id"] not in playback):
                return
            if audio is not None and audio_dir is not None:
                filename = f"{msg['id']}.wav"
                try:
                    (audio_dir / filename).write_bytes(audio)
                except OSError as exc:
                    log.warning("Speech WAV write failed (%s)", type(exc).__name__)
                else:
                    generation = origin.generation if origin else None
                    audio_files[filename] = (generation, relay.clock() + _TTS_TTL_SECONDS)
                    msg = {**msg, "audio_url": f"/tts/{filename}"}
            validate(msg)
            if msg["type"] == "state":
                last_state = msg
                if msg["total"] is None:
                    cart_speech = None
            elif speech and current_cart(msg["id"]) and (conversation is None or origin is not None):
                cart_speech = msg
            for ws in tuple(clients):
                if speech and ws in streaming:
                    continue
                if speech and conversation is not None:
                    entry = playback.get(msg["id"])
                    if entry is None or not current(origin):
                        return
                    recipients = entry.listeners if msg["audio_url"] else entry.legacy_text
                    recipients.add(ws)
                if not await send(ws, msg) or ws not in clients:
                    drop_playback(ws)
                elif msg is cart_speech and current(origin):
                    clients[ws] = msg["id"] if msg["audio_url"] is not None else None

    async def synthesize(msg: dict, origin: _RelaySpeech | None) -> None:
        audio = None
        if tts is not None:
            started = time.monotonic()
            try:
                audio = await tts.synthesize(msg["text"])
            except Exception as exc:
                log.warning("Speech synthesis failed (%s)", type(exc).__name__)
            finally:
                timing_log.info("[timing] tts elapsed_ms=%.1f", (time.monotonic() - started) * 1000)
        await broadcast(msg, origin, audio)

    class AppSpeech:
        def __init__(self):
            self.ids = count(1_000_000)
            self.stream_slots = asyncio.Semaphore(2)  # The sender and one queued prefetch.
            self.stream_lock = asyncio.Lock()
            self.wav_lock = asyncio.Lock()

        async def say(self, text: str, *, source: str, alert: bool = False, speak_id: int | None = None) -> int:
            if speak_id is None:
                speak_id = next(self.ids)
            msg = {"type": "speak", "id": speak_id, "text": text, "audio_url": None}
            origin = latest if source == "relay" else None
            if source == "relay" and (origin is None or origin.id != speak_id or not current(origin)):
                schedule(conversation.on_speech_finished(speak_id))
                return speak_id
            playback[speak_id] = _Playback(task=schedule(self.deliver(msg, source, alert, origin)))
            return speak_id

        async def deliver(self, msg: dict, source: str, alert: bool, origin: _RelaySpeech | None) -> None:
            speak_id = msg["id"]
            try:
                async with asyncio.TaskGroup() as group:
                    if streaming:
                        header = {**msg, "stream": True, "source": source, "alert": alert}
                        group.create_task(self.stream(header, origin))
                    # Keep a WAV of the current cart for reconnecting legacy devices.
                    if clients.keys() - streaming or (origin and origin.is_cart):
                        async with self.wav_lock:
                            if current(origin):
                                await synthesize(msg, origin)
            finally:
                if entry := playback.get(speak_id):
                    entry.task = None
                    release_if_idle(speak_id)

        async def stream(self, header: dict, origin: _RelaySpeech | None) -> None:
            async def pcm() -> AsyncGenerator[bytes, None]:
                if tts is not None:
                    chunks = stream_speech(tts._client, header["text"], model=tts._model, voice=tts._voice)
                    async with aclosing(chunks):
                        async for chunk in chunks:
                            yield chunk

            async with self.stream_slots:
                prepare = _prefetch if self.stream_slots.locked() and current(origin) else aclosing
                async with prepare(pcm()) as chunks:
                    await self.send_stream(header, origin, chunks)

        async def send_stream(self, header: dict, origin: _RelaySpeech | None, chunks: AsyncIterator[bytes]) -> None:
            speak_id = header["id"]
            async with self.stream_lock:
                recipients = streaming.intersection(clients)
                pcm_bytes = 0

                async def frame(data: bytes | dict, *, cancel: bool = False) -> bool:
                    if isinstance(data, dict):
                        validate(data)
                    ending = isinstance(data, dict) and data["type"] == "speak_end"
                    if cancel:
                        for ws in recipients:
                            if clients.get(ws) == speak_id:
                                clients[ws] = None
                        if entry := playback.get(speak_id):
                            entry.listeners.difference_update(recipients)
                    async with sending:
                        for ws in tuple(recipients):
                            entry = playback.get(speak_id)
                            if entry is None or (not cancel and not current(origin)):
                                return False
                            if ws not in clients:
                                recipients.discard(ws)
                                continue
                            if ending:
                                # The client can acknowledge while send() is still returning.
                                entry.listeners.add(ws)
                                if origin and origin.is_cart:
                                    clients[ws] = speak_id
                            if not await send(ws, data) or ws not in clients:
                                recipients.discard(ws)
                                drop_playback(ws)
                            elif ending and not entry.reported and entry.timeout is None:
                                # Release the conversation, but keep unacknowledged deliveries cancellable.
                                delay = pcm_bytes / (SAMPLE_RATE * SAMPLE_WIDTH) + 2
                                entry.timeout = asyncio.get_running_loop().call_later(
                                    delay, report_finished, speak_id, entry,
                                )
                    return bool(recipients)

                try:
                    if await frame(header):
                        prefix = speak_id.to_bytes(4, "little")
                        async for chunk in chunks:
                            if chunk:
                                if not await frame(prefix + chunk):
                                    break
                                pcm_bytes += len(chunk)
                        else:
                            if pcm_bytes and await frame({"type": "speak_end", "id": speak_id}):
                                return
                except Exception as exc:
                    log.warning("Streaming speech failed (%s)", type(exc).__name__)
                await frame({"type": "speak_cancel", "id": speak_id}, cancel=True)

        async def cancel_all(self) -> None:
            await cancel_playback(tuple(playback))

    conversation = conversation_factory(AppSpeech(), relay) if conversation_factory else None

    async def emit(msg: dict) -> None:
        nonlocal latest
        if msg["type"] != "speak":
            await broadcast(msg)
            return
        previous = latest
        latest = origin = _RelaySpeech(msg["id"], relay.speech_generation, msg["id"] == relay.presentation_id)
        if conversation is not None:
            validate(msg)
            if previous and previous.id != origin.id and previous.id in playback:
                await cancel_playback((previous.id,))
                if not current(origin):
                    return
            await conversation.on_relay_speak(msg)
        elif tts is None or background is None:
            await broadcast(msg)
        else:
            schedule(synthesize(msg, latest))

    app.state.emit = emit

    @app.post("/audio")
    async def upload_audio(request: Request) -> dict[str, str]:
        pcm = bytearray()
        async for chunk in request.stream():
            if len(pcm) + len(chunk) > _MAX_PCM_BYTES:
                raise HTTPException(status_code=413, detail="Audio exceeds 15 seconds")
            pcm.extend(chunk)
        if not pcm or len(pcm) % SAMPLE_WIDTH:
            raise HTTPException(status_code=400, detail="Expected 16-bit PCM audio")
        if stt is None:
            raise HTTPException(status_code=503, detail="Speech transcription unavailable")
        started = time.monotonic()
        try:
            transcript = await stt.transcribe(bytes(pcm))
        except Exception as exc:
            log.warning("Speech transcription failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=502, detail="Speech transcription failed") from exc
        finally:
            timing_log.info("[timing] stt elapsed_ms=%.1f", (time.monotonic() - started) * 1000)
        await broadcast({**relay.state_payload(), "caption": transcript})
        if conversation is None:
            await relay.handle_text(transcript)
        else:
            await conversation.on_user_text(transcript)
        return {"transcript": transcript}

    @app.get("/tts/{filename}")
    async def get_speech(filename: str) -> Response:
        if audio_dir is None or not _TTS_FILENAME.fullmatch(filename):
            raise HTTPException(status_code=404)
        entry = audio_files.get(filename)
        if entry is None or entry[0] not in (None, relay.speech_generation):
            raise HTTPException(status_code=404)
        try:
            audio = (audio_dir / filename).read_bytes()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404) from exc
        return Response(audio, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @app.websocket(_SPEC["transport"]["websocket"]["path"])
    async def ws_endpoint(ws: WebSocket, token: str = "") -> None:
        if not authenticated(token):
            await ws.close(code=4401)
            return
        first = True
        transcriber = None
        turn = None
        pcm_bytes = 0

        async def release_hold() -> None:
            if ws in holding:
                holding.remove(ws)
                if not holding:
                    await conversation.on_ptt(False)

        await ws.accept()
        try:
            async with sending:
                state = last_state if last_state is not None else relay.state_payload()
                validate(state)
                await ws.send_json(state)
                clients[ws] = None
                if (
                    state["mood"] == "confirm"
                    and cart_speech is not None
                    and current_cart(cart_speech["id"])
                ):
                    if cart_speech["audio_url"] is not None:
                        clients[ws] = cart_speech["id"]
                    if conversation is not None:
                        replay = playback.setdefault(cart_speech["id"], _Playback(reported=True))
                        recipients = replay.listeners if cart_speech["audio_url"] else replay.legacy_text
                        recipients.add(ws)
                    await ws.send_json(cart_speech)

            acknowledged_id = None
            while True:
                msg = await _receive_frame(ws)
                if isinstance(msg, bytes):
                    if transcriber is None:
                        raise WebSocketException(code=1008)
                    size = len(msg)
                    pcm_bytes += size
                    if pcm_bytes > _MAX_PCM_BYTES:
                        raise WebSocketException(code=1009)
                    if size % SAMPLE_WIDTH or not 20 * _PCM_BYTES_PER_MS <= size <= 200 * _PCM_BYTES_PER_MS:
                        raise WebSocketException(code=1008)
                    transcriber.feed(msg)
                    continue
                kind = msg["type"]
                if kind == "hello":
                    if not first:
                        raise WebSocketException(code=1008)
                    if conversation is None:
                        raise WebSocketException(code=1003, reason="Streaming voice unavailable")
                    async with sending:
                        streaming.add(ws)
                        clients[ws] = None
                        # A cart WAV may have been replayed before the first client frame.
                        for speak_id in drop_playback(ws):
                            cancel = {"type": "speak_cancel", "id": speak_id}
                            validate(cancel)
                            await ws.send_json(cancel)
                    first = False
                    continue
                first = False
                if kind == "ptt_start":
                    if ws not in streaming or transcriber is not None or transcriber_factory is None:
                        raise WebSocketException(code=1008)
                    turn, pcm_bytes = msg["turn"], 0
                    transcriber = transcriber_factory()
                    holding.add(ws)
                    await conversation.on_ptt(True)
                    # The turn buffers mic frames while the upstream session connects.
                    schedule(transcriber.start())
                    await asyncio.sleep(0)
                    continue
                if kind in {"ptt_end", "ptt_cancel"}:
                    if transcriber is None or msg["turn"] != turn:
                        raise WebSocketException(code=1008)
                    log.info("client %s: %s turn=%s bytes=%s", ws.client.host if ws.client else "?", kind, turn, pcm_bytes)
                    text = ""
                    if kind == "ptt_cancel":
                        await transcriber.abort()
                    else:
                        text = await transcriber.finish()
                        reply = {"type": "transcript", "turn": turn, "text": text}
                        validate(reply)
                        async with sending:
                            await ws.send_json(reply)
                    transcriber = None
                    await release_hold()
                    if text.strip():
                        # Start this turn before reading a buffered barge-in, then keep listening.
                        schedule(conversation.on_user_text(text))
                        await asyncio.sleep(0)
                    continue
                if kind in {"speak_done", "confirm_hold"}:
                    speak_id = msg.get("id")
                    log.info("client %s: %s id=%s", ws.client.host if ws.client else "?", kind, speak_id)
                    if current_cart(speak_id) and speak_id == clients.get(ws):
                        if kind == "speak_done":
                            acknowledged_id = speak_id
                        if speak_id == acknowledged_id:
                            await relay.handle_client(msg)
                    if kind == "speak_done" and speak_id is not None and conversation is not None:
                        entry = playback.get(speak_id)
                        if entry:
                            finished = report_finished(speak_id, entry) if ws in entry.listeners else None
                            entry.listeners.discard(ws)
                            entry.legacy_text.discard(ws)
                            release_if_idle(speak_id)
                            if finished:
                                await finished
                    continue
                await relay.handle_client(msg)
        except WebSocketDisconnect:
            pass
        finally:
            clients.pop(ws, None)
            streaming.discard(ws)
            drop_playback(ws)
            if transcriber is not None:
                try:
                    await transcriber.abort()
                finally:
                    await release_hold()

    app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")
    return app
