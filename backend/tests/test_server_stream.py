import asyncio
import json
from functools import partial
from queue import Queue
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import server
from speech import TextToSpeech, _wav


_WS = "/ws?token=test-stream"
_HEADERS = {"X-Beaver-Token": "test-stream"}
_HELLO = {"type": "hello", "stream": True}
_FRAME = b"\x01\x00" * 1_600  # 100 ms at 16 kHz.
_CHUNKS = (b"\x02\x00" * 1_600, b"\x03\x00" * 250)


class FakeRelay:
    def __init__(self):
        self.speech_generation = 1
        self.presentation_id = None
        self.messages = []
        self.taps = Queue()
        self.run_replies = AsyncMock()
        self.handle_timer = AsyncMock()
        self.handle_text = AsyncMock()

    def state_payload(self):
        return {
            "type": "state", "mood": "confirm" if self.presentation_id else "idle",
            "total": "$8.00" if self.presentation_id else None, "items_count": 0,
            "items": [], "caption": "", "store": None, "eta": None, "dry_run": False,
        }

    def clock(self):
        return 0

    async def handle_client(self, msg):
        if msg["type"] == "tap":
            self.taps.put(None)
        else:
            self.messages.append(msg)

    def sync(self, ws):
        # Tap is handled in receive order, so every preceding frame has been read.
        ws.send_json({"type": "tap"})
        self.taps.get(timeout=2)


class FakeConversation:
    def __init__(self, speech, relay):
        self.speech = speech
        self.relay = relay
        self.events = []
        self.on_speech_finished = AsyncMock()

    async def on_user_text(self, text):
        self.events.append(("text", text))

    async def on_ptt(self, holding):
        self.events.append(("ptt", holding))
        if holding:
            await self.speech.cancel_all()

    async def on_relay_speak(self, msg):
        self.events.append(("relay", msg))
        await self.speech.say(
            msg["text"], source="relay", speak_id=msg["id"], alert=msg["id"] == self.relay.presentation_id,
        )


@pytest.fixture
def voice(monkeypatch):
    relay = FakeRelay()
    release = asyncio.Event()
    release.set()
    upstream = object()
    tts = TextToSpeech(upstream, model="test-model", voice="test-voice")
    wav = _wav(_FRAME)
    tts.synthesize = AsyncMock(return_value=wav)
    stt = SimpleNamespace(transcribe=AsyncMock(return_value="Can you hear me?"))

    async def stream_speech(client, text, *, model, voice):
        assert (client, model, voice) == (upstream, "test-model", "test-voice")
        yield _CHUNKS[0]
        await release.wait()
        yield _CHUNKS[1]

    monkeypatch.setattr(server, "stream_speech", stream_speech)
    transcribers = []
    connected_stt = asyncio.Event()
    connected_stt.set()

    def transcriber_factory():
        turn = SimpleNamespace(
            start=AsyncMock(side_effect=connected_stt.wait), feed=Mock(),
            finish=AsyncMock(return_value="Can you hear me?"), abort=AsyncMock(),
        )
        transcribers.append(turn)
        return turn

    conversations = []

    def conversation_factory(speech, order_relay):
        assert order_relay is relay
        conversations.append(FakeConversation(speech, relay))
        return conversations[-1]

    app = server.create_app(
        relay, "test-stream", stt=stt, tts=tts,
        conversation_factory=conversation_factory, transcriber_factory=transcriber_factory,
    )
    with TestClient(app) as client:
        conversation, = conversations
        yield SimpleNamespace(
            client=client, relay=relay, conversation=conversation, transcribers=transcribers,
            emit=app.state.emit, release=release, connected_stt=connected_stt, wav=wav, tts=tts, stt=stt,
        )


def hello(voice, ws):
    assert ws.receive_json()["type"] == "state"
    ws.send_json(_HELLO)
    voice.relay.sync(ws)


def assert_stream(ws, speak, text, *, source, alert):
    speak_id = speak["id"]
    assert speak == {
        "type": "speak", "id": speak_id, "text": text, "audio_url": None,
        "stream": True, "source": source, "alert": alert,
    }
    for chunk in _CHUNKS:
        assert ws.receive_bytes() == speak_id.to_bytes(4, "little") + chunk
    assert ws.receive_json() == {"type": "speak_end", "id": speak_id}


def relay_speak(speak_id, text):
    return {"type": "speak", "id": speak_id, "text": text, "audio_url": None}


def frames_through_end(ws, speak_id):
    frames = []
    while True:
        event = ws.receive()
        assert event["type"] == "websocket.send"
        frame = json.loads(event["text"]) if "text" in event else event["bytes"]
        frames.append(frame)
        if frame == {"type": "speak_end", "id": speak_id}:
            return frames


def test_ptt_round_trip_cancel_and_silence(voice):
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        ws.send_json({"type": "ptt_start", "turn": 1})
        ws.send_bytes(_FRAME * 2)
        ws.send_bytes(_FRAME)
        ws.send_json({"type": "ptt_end", "turn": 1})
        assert ws.receive_json() == {"type": "transcript", "turn": 1, "text": "Can you hear me?"}
        voice.relay.sync(ws)
        first, = voice.transcribers
        first.start.assert_awaited_once()
        assert [call.args for call in first.feed.call_args_list] == [(_FRAME * 2,), (_FRAME,)]
        first.finish.assert_awaited_once()
        assert voice.conversation.events == [("ptt", True), ("ptt", False), ("text", "Can you hear me?")]

        ws.send_json({"type": "ptt_start", "turn": 2})
        ws.send_json({"type": "ptt_cancel", "turn": 2})
        ws.send_json({"type": "ptt_start", "turn": 3})
        voice.relay.sync(ws)
        _, cancelled, silent = voice.transcribers
        cancelled.abort.assert_awaited_once()
        cancelled.finish.assert_not_awaited()
        silent.finish.return_value = ""
        ws.send_bytes(bytes(len(_FRAME) * 2))
        ws.send_bytes(bytes(len(_FRAME)))
        ws.send_json({"type": "ptt_end", "turn": 3})
        assert ws.receive_json() == {"type": "transcript", "turn": 3, "text": ""}
        voice.relay.sync(ws)
        assert voice.conversation.events[3:] == [
            ("ptt", True), ("ptt", False), ("ptt", True), ("ptt", False),
        ]
        assert voice.relay.messages == []


@pytest.mark.parametrize("stream", [True, False])
def test_binary_outside_turn_rejected(voice, stream):
    with voice.client.websocket_connect(_WS) as ws:
        assert ws.receive_json()["type"] == "state"
        if stream:
            ws.send_json(_HELLO)
        ws.send_bytes(_FRAME)
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1008
    assert not voice.transcribers


def test_turn_exceeding_fifteen_seconds_closes_1009(voice):
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        ws.send_json({"type": "ptt_start", "turn": 5})
        for _ in range(75):
            ws.send_bytes(_FRAME * 2)
        voice.relay.sync(ws)
        ws.send_bytes(_FRAME)
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1009
    turn, = voice.transcribers
    assert turn.feed.call_count == 75
    turn.finish.assert_not_awaited()


def test_agent_stream_and_legacy_wav_share_speech_id(voice):
    with voice.client.websocket_connect(_WS) as speaker, voice.client.websocket_connect(_WS) as legacy:
        hello(voice, speaker)
        assert legacy.receive_json()["type"] == "state"
        text = "I hear you."
        speak_id = voice.client.portal.call(partial(voice.conversation.speech.say, text, source="agent"))
        assert speak_id == 1_000_000
        speak = speaker.receive_json()
        assert speak["id"] == speak_id
        assert_stream(speaker, speak, text, source="agent", alert=False)
        legacy_speak = legacy.receive_json()
        assert legacy_speak == {"type": "speak", "id": speak_id, "text": text, "audio_url": f"/tts/{speak_id}.wav"}
        wav = voice.client.get(legacy_speak["audio_url"], headers=_HEADERS)
        assert (wav.status_code, wav.headers["content-type"], wav.content) == (200, "audio/wav", voice.wav)
        voice.tts.synthesize.assert_awaited_once_with(text)
        speaker.send_json({"type": "speak_done", "id": speak_id})
        voice.relay.sync(speaker)
        voice.conversation.on_speech_finished.assert_awaited_with(speak_id)
        assert voice.relay.messages == []


def test_legacy_upload_routes_transcript_to_conversation(voice):
    response = voice.client.post("/audio", content=_FRAME, headers=_HEADERS)
    assert response.json() == {"transcript": "Can you hear me?"}
    assert voice.conversation.events == [("text", "Can you hear me?")]
    voice.stt.transcribe.assert_awaited_once_with(_FRAME)
    voice.relay.handle_text.assert_not_awaited()


def test_legacy_only_server_preserves_wav_and_upload_after_declining_hello():
    relay = FakeRelay()
    stt = SimpleNamespace(transcribe=AsyncMock(return_value="Order a burrito."))
    tts = SimpleNamespace(synthesize=AsyncMock(return_value=_wav(_FRAME)))
    app = server.create_app(relay, "test-stream", stt=stt, tts=tts)
    with TestClient(app) as client:
        with client.websocket_connect(_WS) as ws:
            assert ws.receive_json()["type"] == "state"
            ws.send_json(_HELLO)
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 1003
        with client.websocket_connect(_WS) as ws:
            assert ws.receive_json()["type"] == "state"
            assert client.post("/audio", content=_FRAME, headers=_HEADERS).status_code == 200
            relay.handle_text.assert_awaited_once_with("Order a burrito.")
            assert ws.receive_json()["caption"] == "Order a burrito."
            client.portal.call(app.state.emit, {"type": "speak", "id": 1, "text": "Hi.", "audio_url": None})
            assert ws.receive_json()["audio_url"] == "/tts/1.wav"


def test_streamed_cart_requires_delivery_and_done_on_the_same_socket(voice):
    cart = {"type": "speak", "id": 7, "text": "One burrito, $8.00 total.", "audio_url": None}
    done = {"type": "speak_done", "id": 7}
    hold = {"type": "confirm_hold", "id": 7, "total": "$8.00"}
    with voice.client.websocket_connect(_WS) as speaker:
        hello(voice, speaker)
        voice.relay.presentation_id = 7
        voice.release.clear()
        voice.client.portal.call(voice.emit, cart)
        speak = speaker.receive_json()
        assert speak == {**cart, "source": "relay", "stream": True, "alert": True}
        assert speaker.receive_bytes() == (7).to_bytes(4, "little") + _CHUNKS[0]
        speaker.send_json(done)
        speaker.send_json(hold)
        voice.relay.sync(speaker)
        assert voice.relay.messages == []
        voice.conversation.on_speech_finished.assert_not_awaited()
        with voice.client.websocket_connect(_WS) as late:
            hello(voice, late)
            voice.client.portal.call(voice.release.set)
            assert speaker.receive_bytes() == (7).to_bytes(4, "little") + _CHUNKS[1]
            assert speaker.receive_json() == {"type": "speak_end", "id": 7}
            late.send_json(done)
            late.send_json(hold)
            voice.relay.sync(late)
            voice.conversation.on_speech_finished.assert_not_awaited()
            speaker.send_json(hold)
            voice.relay.sync(speaker)
            assert voice.relay.messages == []
            speaker.send_json(done)
            speaker.send_json(hold)
            voice.relay.sync(speaker)
            assert voice.relay.messages == [done, hold]
        assert voice.conversation.events == [("relay", cart)]


def test_cart_ack_while_speak_end_send_is_still_returning(voice, monkeypatch):
    release_end = asyncio.Event()
    send_json = server.WebSocket.send_json

    async def delayed_end(ws, msg):
        await send_json(ws, msg)
        if msg["type"] == "speak_end":
            await release_end.wait()

    monkeypatch.setattr(server.WebSocket, "send_json", delayed_end)
    cart = relay_speak(7, "One burrito, $8.00 total.")
    done = {"type": "speak_done", "id": 7}
    hold = {"type": "confirm_hold", "id": 7, "total": "$8.00"}
    handle_client = voice.relay.handle_client

    async def handle_and_emit(msg):
        if msg == hold:
            await voice.emit(voice.relay.state_payload())
        await handle_client(msg)

    monkeypatch.setattr(voice.relay, "handle_client", handle_and_emit)
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        voice.relay.presentation_id = 7
        voice.client.portal.call(voice.emit, cart)
        try:
            assert_stream(ws, ws.receive_json(), cart["text"], source="relay", alert=True)
            ws.send_json(done)
            voice.relay.sync(ws)
            assert voice.relay.messages == [done]
            voice.conversation.on_speech_finished.assert_awaited_once_with(7)
        finally:
            voice.client.portal.call(release_end.set)
        ws.send_json(hold)
        voice.relay.sync(ws)
        assert ws.receive_json() == voice.relay.state_payload()
        assert voice.relay.messages == [done, hold]


def test_relay_superseded_during_header_fanout_cancels_that_header(voice, monkeypatch):
    old, new = relay_speak(10, "Checking."), relay_speak(11, "Order ready.")
    header_sent = Event()
    release_header = asyncio.Event()
    send_json = server.WebSocket.send_json

    async def delayed_header(ws, msg):
        await send_json(ws, msg)
        if msg["type"] == "speak" and msg["id"] == old["id"] and not header_sent.is_set():
            header_sent.set()
            await release_header.wait()

    monkeypatch.setattr(server.WebSocket, "send_json", delayed_header)
    with voice.client.websocket_connect(_WS) as a, voice.client.websocket_connect(_WS) as b:
        for ws in (a, b):
            hello(voice, ws)
        voice.client.portal.call(voice.emit, old)
        try:
            assert header_sent.wait(timeout=2)
            newest = voice.client.portal.start_task_soon(voice.emit, new)
            voice.client.portal.call(asyncio.sleep, 0)
        finally:
            voice.client.portal.call(release_header.set)
        newest.result(timeout=2)
        heard_old = False
        for ws in (a, b):
            frames = frames_through_end(ws, new["id"])
            controls = [(f["type"], f["id"]) for f in frames if isinstance(f, dict)]
            if ("speak", old["id"]) in controls:
                heard_old = True
                assert controls == [
                    ("speak", old["id"]), ("speak_cancel", old["id"]),
                    ("speak", new["id"]), ("speak_end", new["id"]),
                ]
        assert heard_old


@pytest.mark.parametrize("occupy_prefetch", [False, True], ids=["prefetched", "queued"])
def test_relay_supersession_cancels_pending_speech(voice, monkeypatch, occupy_prefetch):
    old, new = relay_speak(10, "Checking."), relay_speak(11, "Order ready.")
    first = "First sentence."
    second = "Second sentence."
    release_first = asyncio.Event()
    prefetched = Event()

    async def stream(client, text, *, model, voice):
        if text == first:
            await release_first.wait()
        if text == (second if occupy_prefetch else old["text"]):
            prefetched.set()
        yield _FRAME

    monkeypatch.setattr(server, "stream_speech", stream)
    with voice.client.websocket_connect(_WS) as ws, voice.client.websocket_connect(_WS) as legacy:
        hello(voice, ws)
        assert legacy.receive_json()["type"] == "state"
        call = voice.client.portal.call
        say = partial(voice.conversation.speech.say, source="agent")
        first_id = call(say, first)
        assert ws.receive_json()["id"] == legacy.receive_json()["id"] == first_id
        second_id = None
        if occupy_prefetch:
            second_id = call(say, second)
            assert legacy.receive_json()["id"] == second_id
            assert prefetched.wait(timeout=2)
        call(voice.emit, old)
        assert legacy.receive_json()["audio_url"] == "/tts/10.wav"
        try:
            assert prefetched.wait(timeout=2)
            call(voice.emit, new)
        finally:
            call(release_first.set)
        frames = frames_through_end(ws, new["id"])
        cancel = {"type": "speak_cancel", "id": old["id"]}
        controls = [(f["type"], f["id"]) for f in frames if isinstance(f, dict)]
        assert frames.count(cancel) == 1
        assert ("speak", old["id"]) not in controls
        assert old["id"].to_bytes(4, "little") + _FRAME not in frames
        assert controls.index(("speak_cancel", old["id"])) < controls.index(("speak", new["id"]))
        assert ("speak_end", first_id) in controls
        if occupy_prefetch:
            assert ("speak_end", second_id) in controls
        assert legacy.receive_json() == cancel
        assert legacy.receive_json()["audio_url"] == "/tts/11.wav"


def test_new_relay_cancels_stream_already_queued_in_browser(voice):
    old, new = relay_speak(10, "Checking."), relay_speak(11, "Order ready.")
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        voice.client.portal.call(voice.emit, old)
        assert_stream(ws, ws.receive_json(), old["text"], source="relay", alert=False)
        voice.client.portal.call(voice.emit, new)
        assert ws.receive_json() == {"type": "speak_cancel", "id": old["id"]}
        assert_stream(ws, ws.receive_json(), new["text"], source="relay", alert=False)


@pytest.mark.parametrize("source", ["agent", "relay"])
def test_playback_timeout_starts_at_stream_end_and_never_acknowledges_a_cart(voice, monkeypatch, source):
    call = voice.client.portal.call
    loop = call(asyncio.get_running_loop)
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)

    async def advance(seconds):
        nonlocal now
        now += seconds
        # Drain the due timer, the awakened coroutine, and any scheduled notification.
        for _ in range(3):
            await asyncio.sleep(0)

    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        voice.release.clear()
        if source == "agent":
            speak_id = call(partial(voice.conversation.speech.say, "I hear you.", source="agent"))
        else:
            speak_id = voice.relay.presentation_id = 7
            call(voice.emit, relay_speak(speak_id, "One burrito, $8.00 total."))
        assert ws.receive_json()["id"] == speak_id
        prefix = speak_id.to_bytes(4, "little")
        assert ws.receive_bytes() == prefix + _CHUNKS[0]
        call(advance, 30)
        finished = voice.conversation.on_speech_finished
        finished.assert_not_awaited()
        call(voice.release.set)
        assert ws.receive_bytes() == prefix + _CHUNKS[1]
        assert ws.receive_json() == {"type": "speak_end", "id": speak_id}
        voice.relay.sync(ws)

        duration = sum(map(len, _CHUNKS)) / (16_000 * 2)
        call(advance, duration + 2 - 0.001)
        finished.assert_not_awaited()
        call(advance, 0.002)
        finished.assert_awaited_once_with(speak_id)
        done = {"type": "speak_done", "id": speak_id}
        hold = {"type": "confirm_hold", "id": speak_id, "total": "$8.00"}
        if source == "relay":
            ws.send_json(hold)
            voice.relay.sync(ws)
            assert voice.relay.messages == []
        ws.send_json(done)
        if source == "relay":
            ws.send_json(hold)
        voice.relay.sync(ws)
        finished.assert_awaited_once_with(speak_id)
        assert voice.relay.messages == ([done, hold] if source == "relay" else [])


@pytest.mark.parametrize("source,has_wav", [("agent", True), ("relay", True), ("agent", False)])
def test_barge_in_cancels_speech_on_its_legacy_recipient(voice, source, has_wav):
    if not has_wav:
        voice.tts.synthesize.side_effect = OSError("synthesis failed")
    with voice.client.websocket_connect(_WS) as legacy:
        assert legacy.receive_json()["type"] == "state"
        call = voice.client.portal.call
        if source == "agent":
            speak_id = call(partial(voice.conversation.speech.say, "I hear you.", source="agent"))
        else:
            speak_id = 7
            call(voice.emit, relay_speak(speak_id, "Checking."))
        speech = legacy.receive_json()
        assert speech["id"] == speak_id
        assert speech["audio_url"] == (f"/tts/{speak_id}.wav" if has_wav else None)
        with voice.client.websocket_connect(_WS) as late, voice.client.websocket_connect(_WS) as browser:
            assert late.receive_json()["type"] == "state"
            hello(voice, browser)
            browser.send_json({"type": "ptt_start", "turn": 1})
            voice.relay.sync(browser)
            for ws in (legacy, late):
                ws.send_json({"type": "invalid"})  # Ordered close bounds the reads even if cancel is missing.
            assert legacy.receive_json() == {"type": "speak_cancel", "id": speak_id}
            assert legacy.receive()["type"] == late.receive()["type"] == "websocket.close"


def test_barge_in_cancels_cart_stream_and_leaves_cart_unarmed(voice):
    cart = {"type": "speak", "id": 11, "text": "One burrito, $8.00 total.", "audio_url": None}
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        voice.relay.presentation_id = 11
        voice.release.clear()
        voice.client.portal.call(voice.emit, cart)
        assert ws.receive_json()["id"] == 11
        assert ws.receive_bytes() == (11).to_bytes(4, "little") + _CHUNKS[0]
        ws.send_json({"type": "ptt_start", "turn": 2})
        assert ws.receive_json() == {"type": "speak_cancel", "id": 11}
        voice.client.portal.call(voice.release.set)
        ws.send_json({"type": "ptt_cancel", "turn": 2})
        ws.send_json({"type": "speak_done", "id": 11})
        ws.send_json({"type": "confirm_hold", "id": 11, "total": "$8.00"})
        voice.relay.sync(ws)
        assert voice.relay.messages == []


@pytest.mark.parametrize("partial", [False, True], ids=["empty", "interrupted"])
def test_incomplete_cart_audio_never_arms_the_stream_socket(voice, monkeypatch, partial):
    async def incomplete(client, text, *, model, voice):
        if partial:
            yield _CHUNKS[0]
            raise OSError("stream interrupted")

    monkeypatch.setattr(server, "stream_speech", incomplete)
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        voice.relay.presentation_id = 1
        voice.client.portal.call(voice.emit, {"type": "speak", "id": 1, "text": "Cart ready.", "audio_url": None})
        assert ws.receive_json()["type"] == "speak"
        if partial:
            assert ws.receive_bytes() == (1).to_bytes(4, "little") + _CHUNKS[0]
        assert ws.receive_json() == {"type": "speak_cancel", "id": 1}
        ws.send_json({"type": "speak_done", "id": 1})
        ws.send_json({"type": "confirm_hold", "id": 1, "total": "$8.00"})
        voice.relay.sync(ws)
        assert voice.relay.messages == []


@pytest.fixture
def queued_clauses(voice, monkeypatch):
    first, second, third = "First sentence.", "Second sentence.", "Third sentence."
    chunks = {first: (b"a1", b"a2"), second: (b"b1", b"b2"), third: (b"c1", b"c2")}
    release = {text: asyncio.Event() for text in chunks}
    release[third].set()
    started = {}
    finished = {}
    prefetched = Event()
    cancelled = Queue()

    async def stream_speech(client, text, *, model, voice):
        started[text] = monotonic()
        try:
            yield chunks[text][0]
            if text == second:
                prefetched.set()
            await asyncio.wait_for(release[text].wait(), timeout=5)
            yield chunks[text][1]
        except (asyncio.CancelledError, GeneratorExit):
            cancelled.put(text)
            raise
        finally:
            finished[text] = monotonic()

    monkeypatch.setattr(server, "stream_speech", stream_speech)
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        call = voice.client.portal.call
        say = partial(voice.conversation.speech.say, source="agent")
        first_id = call(say, first)
        header = ws.receive_json()
        assert (header["type"], header["id"], header["text"]) == ("speak", first_id, first)
        assert ws.receive_bytes() == first_id.to_bytes(4, "little") + b"a1"
        second_id = call(say, second)
        assert second_id == first_id + 1
        assert prefetched.wait(timeout=2), "Second clause did not prefetch while the first was streaming"
        yield SimpleNamespace(
            ws=ws, first_id=first_id, second_id=second_id, started=started, finished=finished,
            release_first=release[first].set, release_second=release[second].set, cancelled=cancelled,
        )


def test_prefetched_clause_streams_in_order(voice, queued_clauses):
    clauses = queued_clauses
    first_prefix = clauses.first_id.to_bytes(4, "little")
    second_prefix = clauses.second_id.to_bytes(4, "little")
    third_id = voice.client.portal.call(partial(voice.conversation.speech.say, "Third sentence.", source="agent"))
    voice.client.portal.call(clauses.release_first)
    assert clauses.ws.receive_bytes() == first_prefix + b"a2"
    assert clauses.ws.receive_json() == {"type": "speak_end", "id": clauses.first_id}
    assert clauses.started["Second sentence."] < clauses.finished["First sentence."]
    header = clauses.ws.receive_json()
    assert (header["type"], header["id"], header["text"]) == ("speak", clauses.second_id, "Second sentence.")
    assert clauses.ws.receive_bytes() == second_prefix + b"b1"
    voice.client.portal.call(clauses.release_second)
    assert clauses.ws.receive_bytes() == second_prefix + b"b2"
    assert clauses.ws.receive_json() == {"type": "speak_end", "id": clauses.second_id}
    assert clauses.ws.receive_json()["id"] == third_id
    for chunk in (b"c1", b"c2"):
        assert clauses.ws.receive_bytes() == third_id.to_bytes(4, "little") + chunk
    assert clauses.ws.receive_json() == {"type": "speak_end", "id": third_id}
    assert clauses.started["Third sentence."] >= clauses.finished["First sentence."]


def test_cancel_all_drops_prefetched_audio(voice, queued_clauses):
    clauses = queued_clauses
    voice.client.portal.call(voice.conversation.speech.cancel_all)
    for speak_id in (clauses.first_id, clauses.second_id):
        assert clauses.ws.receive_json() == {"type": "speak_cancel", "id": speak_id}
    assert {clauses.cancelled.get(timeout=2) for _ in range(2)} == {"First sentence.", "Second sentence."}
    clauses.ws.send_json({"type": "invalid"})
    assert clauses.ws.receive()["type"] == "websocket.close"


def test_barge_in_cancels_playing_stream_and_outstanding_clauses(voice):
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)

        def say(text):
            return voice.client.portal.call(partial(voice.conversation.speech.say, text, source="agent"))

        playing = say("First sentence.")
        assert_stream(ws, ws.receive_json(), "First sentence.", source="agent", alert=False)
        voice.release.clear()
        streaming = say("Second sentence.")
        assert ws.receive_json()["id"] == streaming
        assert ws.receive_bytes() == streaming.to_bytes(4, "little") + _CHUNKS[0]
        queued = say("Third sentence.")

        ws.send_json({"type": "ptt_start", "turn": 1})
        voice.relay.sync(ws)
        ws.send_json({"type": "ptt_cancel", "turn": 1})
        ws.send_json({"type": "invalid"})  # Ordered close after all cancel frames.
        cancelled = []
        while (frame := ws.receive())["type"] != "websocket.close":
            if "text" in frame:
                msg = json.loads(frame["text"])
                if msg["type"] == "speak_cancel":
                    cancelled.append(msg["id"])
                else:
                    assert (msg["type"], msg["id"]) == ("speak", queued)
        assert sorted(cancelled) == sorted([playing, streaming, queued])


def test_changed_generation_discards_in_flight_cart(voice):
    cart = {"type": "speak", "id": 3, "text": "One burrito, $8.00 total.", "audio_url": None}
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        voice.relay.presentation_id = 3
        voice.release.clear()
        voice.client.portal.call(voice.emit, cart)
        assert ws.receive_json()["id"] == 3
        assert ws.receive_bytes() == (3).to_bytes(4, "little") + _CHUNKS[0]
        voice.relay.speech_generation += 1
        voice.client.portal.call(voice.release.set)
        ws.send_json({"type": "speak_done", "id": 3})
        ws.send_json({"type": "confirm_hold", "id": 3, "total": "$8.00"})
        voice.relay.sync(ws)
        assert voice.relay.messages == []
        ws.send_json({"type": "invalid"})
        while (frame := ws.receive())["type"] != "websocket.close":
            assert json.loads(frame["text"]) == {"type": "speak_cancel", "id": 3}


def test_next_press_interrupts_speech_while_user_text_is_still_running(voice):
    responding = asyncio.Event()

    async def on_user_text(text):
        await voice.conversation.speech.say("I hear you.", source="agent")
        await responding.wait()

    voice.conversation.on_user_text = on_user_text
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        voice.release.clear()
        ws.send_json({"type": "ptt_start", "turn": 1})
        ws.send_bytes(_FRAME * 2)
        ws.send_bytes(_FRAME)
        ws.send_json({"type": "ptt_end", "turn": 1})
        assert ws.receive_json()["type"] == "transcript"
        speak_id = ws.receive_json()["id"]
        assert ws.receive_bytes() == speak_id.to_bytes(4, "little") + _CHUNKS[0]
        try:
            ws.send_json({"type": "ptt_start", "turn": 2})
            voice.relay.sync(ws)
            assert ws.receive_json() == {"type": "speak_cancel", "id": speak_id}
            ws.send_json({"type": "ptt_cancel", "turn": 2})
        finally:
            voice.client.portal.call(responding.set)


@pytest.mark.parametrize("messages", [
    [{"type": "hello", "stream": 1}],
    [{"type": "tap"}, _HELLO],
    [_HELLO, {"type": "ptt_start", "turn": 1}, {"type": "ptt_end", "turn": 2}],
], ids=["invalid-hello", "late-hello", "wrong-turn"])
def test_invalid_stream_controls_close_1008(voice, messages):
    with voice.client.websocket_connect(_WS) as ws:
        ws.receive_json()
        for msg in messages:
            ws.send_json(msg)
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1008


def test_disconnect_during_ptt_aborts_turn_and_releases_hold(voice):
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        ws.send_json({"type": "ptt_start", "turn": 4})
        voice.relay.sync(ws)
    turn, = voice.transcribers
    turn.abort.assert_awaited_once()
    turn.finish.assert_not_awaited()
    assert voice.conversation.events == [("ptt", True), ("ptt", False)]


def test_slow_stt_connection_allows_pcm_and_short_press_cancellation(voice):
    voice.connected_stt.clear()
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        ws.send_json({"type": "ptt_start", "turn": 1})
        ws.send_bytes(_FRAME)
        ws.send_json({"type": "ptt_cancel", "turn": 1})
        try:
            voice.relay.sync(ws)
            turn, = voice.transcribers
            turn.feed.assert_called_once_with(_FRAME)
            turn.abort.assert_awaited_once()
            assert voice.conversation.events == [("ptt", True), ("ptt", False)]
        finally:
            voice.client.portal.call(voice.connected_stt.set)


def test_barge_in_after_legacy_ack_revokes_streamed_cart(voice):
    cart = {"type": "speak", "id": 9, "text": "One burrito, $8.00 total.", "audio_url": None}
    done = {"type": "speak_done", "id": 9}
    with voice.client.websocket_connect(_WS) as ws, voice.client.websocket_connect(_WS) as legacy:
        hello(voice, ws)
        legacy.receive_json()
        voice.relay.presentation_id = 9
        voice.client.portal.call(voice.emit, cart)
        assert_stream(ws, ws.receive_json(), cart["text"], source="relay", alert=True)
        assert legacy.receive_json()["audio_url"] == "/tts/9.wav"
        legacy.send_json(done)
        voice.relay.sync(legacy)
        assert voice.relay.messages == [done]
        ws.send_json({"type": "ptt_start", "turn": 1})
        assert ws.receive_json() == {"type": "speak_cancel", "id": 9}
        ws.send_json(done)
        ws.send_json({"type": "confirm_hold", "id": 9, "total": "$8.00"})
        voice.relay.sync(ws)
        assert voice.relay.messages == [done]


def test_cart_wav_finishing_after_stream_playback_does_not_duplicate_completion(voice):
    cart = {"type": "speak", "id": 2, "text": "One burrito, $8.00 total.", "audio_url": None}
    release_wav = asyncio.Event()

    async def delayed_wav(text):
        await release_wav.wait()
        return voice.wav

    voice.tts.synthesize.side_effect = delayed_wav
    with voice.client.websocket_connect(_WS) as ws:
        hello(voice, ws)
        voice.relay.presentation_id = 2
        voice.client.portal.call(voice.emit, cart)
        assert_stream(ws, ws.receive_json(), cart["text"], source="relay", alert=True)
        ws.send_json({"type": "speak_done", "id": 2})
        voice.relay.sync(ws)
        voice.conversation.on_speech_finished.assert_awaited_once_with(2)
        voice.client.portal.call(release_wav.set)
        assert voice.client.get("/tts/2.wav", headers=_HEADERS).content == voice.wav
        voice.relay.sync(ws)
        voice.conversation.on_speech_finished.assert_awaited_once_with(2)
