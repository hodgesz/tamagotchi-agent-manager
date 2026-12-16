import asyncio
import json
import logging
import re
import time
from decimal import Decimal
from hmac import digest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import serve
import server
from config import Config
from llm import Item, Summary
from server import create_app
from speech import _wav
from transport import Reply, framing


_SECRET = "test-voice-secret"
_HEADERS = {"X-Beaver-Token": _SECRET}
_WS = f"/ws?token={_SECRET}"
_COOKIE = digest(_SECRET.encode(), b"busy-beaver:static-cookie:v1", "sha256").hex()


@pytest.fixture
def voice(tmp_path, monkeypatch, request):
    cfg = Config(
        "", "", "", "fixture", None, secret=_SECRET,
        orders_log=tmp_path / "orders.jsonl", dry_run=getattr(request, "param", True),
        turn_quiet_seconds=0,
    )
    wav = _wav(b"\x01\x00\xfe\xff")
    transcribe = AsyncMock(return_value="Two burritos")
    synthesize = AsyncMock(return_value=wav)
    summary = Summary(
        "Cart ready.", "cart", Decimal("21.39"), "$21.39", [Item("burritos", 2)],
        "30–40 min", "Demo Taqueria",
    )
    outbox = asyncio.Queue()

    async def replies():
        while True:
            yield await outbox.get()

    transport = SimpleNamespace(send=AsyncMock(), send_confirm=AsyncMock(), replies=replies)
    summarizer = SimpleNamespace(summarize=AsyncMock(return_value=summary))
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "index.html").write_text("Busy Beaver", encoding="utf-8")

    def app_with_static(order_relay, secret, **kwargs):
        nonlocal relay
        relay = order_relay
        return create_app(relay, secret, web_dir=web_dir, **kwargs)

    relay = None
    monkeypatch.setattr(serve, "create_app", app_with_static)
    app = serve.build_app(
        cfg, transport, summarizer, SimpleNamespace(transcribe=transcribe),
        SimpleNamespace(synthesize=synthesize),
    )
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, transport=transport, outbox=outbox, transcribe=transcribe,
            summarize=summarizer.summarize, synthesize=synthesize, wav=wav, orders_log=cfg.orders_log,
            relay=relay,
        )


@pytest.mark.parametrize("verbatim", [False, True], ids=["provider", "verbatim"])
def test_voice_turn_logs_each_stage_once(voice, caplog, verbatim):
    caplog.set_level(logging.INFO, logger="beaver.timing")
    reply = "Chicken or beef?" if verbatim else "FINAL TOTAL: $21.39"
    with voice.client.websocket_connect(_WS) as ws:
        ws.receive_json()
        response = voice.client.post("/audio", headers=_HEADERS, content=b"\x00\x00")
        assert response.status_code == 200
        assert ws.receive_json()["caption"] == "Two burritos"
        assert ws.receive_json()["mood"] == "thinking"

        now = time.time()
        voice.client.portal.call(voice.outbox.put_nowait, Reply("reply", reply, now, now))
        assert ws.receive_json()["mood"] == ("idle" if verbatim else "confirm")
        assert ws.receive_json()["audio_url"] == "/tts/1.wav"

    messages = [record.getMessage() for record in caplog.records if record.name == "beaver.timing"]
    mode = "verbatim" if verbatim else "provider"
    for message, stage in zip(messages, ["stt", "group-ready", "summary", "tts"], strict=True):
        suffix = f" mode={mode}" if stage == "summary" else ""
        assert re.fullmatch(rf"\[timing\] {stage} elapsed_ms=\d+\.\d{suffix}", message)


@pytest.mark.parametrize("headers", [{}, {"X-Beaver-Token": "wrong"}])
def test_http_endpoints_require_header(voice, headers):
    client = voice.client
    assert client.post("/audio", headers=headers, content=b"\x00\x00").status_code == 401
    assert client.get("/tts/1.wav", headers=headers).status_code == 401
    assert client.get("/", headers=headers).status_code == 401
    assert client.get("/?token=wrong", headers=headers).status_code == 401
    assert client.get("/", headers=_HEADERS).text == "Busy Beaver"
    assert client.get("/tts/1.wav", headers=_HEADERS).status_code == 404
    voice.transcribe.assert_not_awaited()


@pytest.mark.parametrize("path", ["/ws", "/ws?token=wrong"])
def test_websocket_requires_query_token(voice, path):
    with pytest.raises(WebSocketDisconnect) as exc, voice.client.websocket_connect(path):
        pytest.fail("WebSocket accepted an invalid token")
    assert exc.value.code == 4401


def test_audio_enforces_byte_limit_on_raw_and_chunked_uploads(voice):
    client = voice.client
    pcm = b"\x00\x00" * 240_000
    assert client.post("/audio", headers=_HEADERS, content=pcm + b"\x00").status_code == 413
    assert client.post("/audio", headers=_HEADERS, content=iter([pcm, b"\x00"])).status_code == 413
    assert client.post("/audio", headers=_HEADERS, content=b"\x00").status_code == 400
    voice.transcribe.assert_not_awaited()
    response = client.post("/audio", headers=_HEADERS, content=pcm)
    assert response.json() == {"transcript": "Two burritos"}
    voice.transcribe.assert_awaited_once_with(pcm)


def test_voice_cart_requires_matching_playback_and_hold(voice):
    client = voice.client
    with client.websocket_connect(_WS) as ws:
        assert ws.receive_json()["mood"] == "idle"
        response = client.post("/audio", headers=_HEADERS, content=b"\x00\x00")
        assert response.json() == {"transcript": "Two burritos"}
        assert ws.receive_json()["caption"] == "Two burritos"
        assert ws.receive_json()["mood"] == "thinking"
        voice.transport.send.assert_awaited_once_with("Two burritos", framing=framing(True))

        now = time.time()
        client.portal.call(voice.outbox.put_nowait, Reply("cart", "FINAL TOTAL: $21.39", now, now))
        state = ws.receive_json()
        speech = ws.receive_json()
        assert (state["mood"], state["items_count"], state["total"]) == ("confirm", 2, "$21.39")
        assert (state["store"], state["items"], state["eta"]) == (
            "Demo Taqueria", ["2× burritos"], "30–40 min",
        )
        assert speech == {
            "type": "speak",
            "id": 1,
            "text": "2 burritos from Demo Taqueria, $21.39 total, arriving in 30–40 min. Hold the button to order.",
            "audio_url": "/tts/1.wav",
        }
        voice.synthesize.assert_awaited_once_with(speech["text"])
        assert client.get(speech["audio_url"]).status_code == 401
        audio = client.get(speech["audio_url"], headers=_HEADERS)
        assert audio.headers["content-type"] == "audio/wav"
        assert audio.content == voice.wav

        ws.send_json({"type": "confirm_hold", "id": speech["id"], "total": "$21.39"})
        ws.send_json({"type": "tap"})
        assert ws.receive_json()["mood"] == "confirm"
        repeated = ws.receive_json()
        assert repeated["id"] != speech["id"]
        assert repeated["text"] == speech["text"]

    with client.websocket_connect(_WS) as ws:
        assert ws.receive_json()["mood"] == "confirm"
        assert ws.receive_json() == repeated
        ws.send_json({"type": "speak_done", "id": repeated["id"]})
        ws.send_json({"type": "confirm_hold", "id": repeated["id"], "total": "$21.39"})
        result = ws.receive_json()
        assert result == {**state, "mood": "ordered", "caption": "Dry run, nothing ordered", "dry_run": True}
        assert ws.receive_json()["text"] == "Dry run: I'd have ordered from Demo Taqueria for $21.39. Nothing was sent."
    voice.transport.send_confirm.assert_not_awaited()
    cart, confirm = map(json.loads, voice.orders_log.read_text().splitlines())
    assert (cart["kind"], confirm["kind"], confirm["dry_run"], confirm["total"]) == (
        "cart", "confirm", True, "21.39"
    )


def test_acknowledgement_before_cart_speech_does_not_arm_it(voice):
    client = voice.client
    started = asyncio.Event()
    release = asyncio.Event()

    async def synthesize(_text):
        started.set()
        await release.wait()
        return voice.wav

    voice.synthesize.side_effect = synthesize
    with client.websocket_connect(_WS) as ws:
        ws.receive_json()
        assert client.post("/audio", headers=_HEADERS, content=b"\x00\x00").status_code == 200
        ws.receive_json()
        ws.receive_json()
        now = time.time()
        client.portal.call(voice.outbox.put_nowait, Reply("cart", "FINAL TOTAL: $21.39", now, now))
        assert ws.receive_json()["mood"] == "confirm"
        client.portal.call(started.wait)
        ws.send_json({"type": "speak_done", "id": 1})
        ws.send_json({"type": "confirm_hold"})
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1008
        client.portal.call(release.set)

    with client.websocket_connect(_WS) as ws:
        assert ws.receive_json()["mood"] == "confirm"
        speech = ws.receive_json()
        assert speech["id"] == 1
        ws.send_json({"type": "confirm_hold", "id": speech["id"], "total": "$21.39"})
        ws.send_json({"type": "tap"})
        assert ws.receive_json()["mood"] == "confirm"
        assert ws.receive_json()["id"] != speech["id"]


def present_cart(voice, ws):
    assert ws.receive_json()["mood"] == "idle"
    assert voice.client.post("/audio", headers=_HEADERS, content=b"\x00\x00").status_code == 200
    ws.receive_json()
    assert ws.receive_json()["mood"] == "thinking"
    now = time.time()
    voice.client.portal.call(voice.outbox.put_nowait, Reply("cart", "FINAL TOTAL: $21.39", now, now))
    assert ws.receive_json()["mood"] == "confirm"
    return ws.receive_json()


def test_cart_hold_requires_ack_on_same_socket(voice):
    client = voice.client
    with client.websocket_connect(_WS) as speaker:
        speech = present_cart(voice, speaker)
        done = {"type": "speak_done", "id": speech["id"]}
        hold = {"type": "confirm_hold", "id": speech["id"], "total": "$21.39"}
        speaker.send_json(done)
        # The invalid message provides an ordered barrier after the acknowledgment.
        speaker.send_json({"type": "confirm_hold"})
        with pytest.raises(WebSocketDisconnect):
            speaker.receive_json()

    with client.websocket_connect(_WS) as listener:
        assert listener.receive_json()["mood"] == "confirm"
        assert listener.receive_json() == speech
        listener.send_json(hold)
        listener.send_json({"type": "confirm_hold"})
        with pytest.raises(WebSocketDisconnect):
            listener.receive_json()

    with client.websocket_connect(_WS) as listener:
        assert listener.receive_json()["mood"] == "confirm"
        assert listener.receive_json() == speech
        listener.send_json(done)
        listener.send_json(hold)
        assert listener.receive_json()["mood"] == "ordered"


@pytest.mark.parametrize("failure", [RuntimeError("provider failure"), TimeoutError()])
def test_silent_cart_needs_fresh_audio(voice, failure):
    voice.synthesize.side_effect = [failure, voice.wav, voice.wav]
    with voice.client.websocket_connect(_WS) as ws:
        speech = present_cart(voice, ws)
        assert speech["audio_url"] is None
        assert speech["text"].startswith("2 burritos from Demo Taqueria, $21.39 total")
        ws.send_json({"type": "speak_done", "id": speech["id"]})
        ws.send_json({"type": "confirm_hold", "id": speech["id"], "total": "$21.39"})
        ws.send_json({"type": "tap"})
        assert ws.receive_json()["mood"] == "confirm"
        retry = ws.receive_json()
        assert retry["id"] != speech["id"] and retry["text"] == speech["text"]
        assert voice.client.get(retry["audio_url"], headers=_HEADERS).content == voice.wav
        ws.send_json({"type": "speak_done", "id": retry["id"]})
        ws.send_json({"type": "confirm_hold", "id": retry["id"], "total": "$21.39"})
        assert ws.receive_json()["mood"] == "ordered"


def test_change_while_cart_waits_is_sent_and_disarms_the_old_cart(voice):
    with voice.client.websocket_connect(_WS) as ws:
        speech = present_cart(voice, ws)
        ws.send_json({"type": "speak_done", "id": speech["id"]})
        voice.transcribe.return_value = "Add fries"
        response = voice.client.post("/audio", headers=_HEADERS, content=b"\x00\x00")
        assert response.json() == {"transcript": "Add fries"}
        assert ws.receive_json()["caption"] == "Add fries"
        updating = ws.receive_json()
        assert (updating["mood"], updating["caption"]) == ("thinking", "Updating your order…")
        assert voice.relay.presentation_id is None
        ws.send_json({"type": "confirm_hold", "id": speech["id"], "total": "$21.39"})
    assert voice.transport.send.await_count == 2
    assert voice.transport.send.await_args.args[0] == "Add fries"
    assert voice.relay.state_payload()["mood"] == "thinking"


def test_new_voice_order_leaves_the_dry_run_result_and_waits_for_discard(voice):
    client = voice.client
    with client.websocket_connect(_WS) as ws:
        speech = present_cart(voice, ws)
        ws.send_json({"type": "speak_done", "id": speech["id"]})
        ws.send_json({"type": "confirm_hold", "id": speech["id"], "total": "$21.39"})
        assert ws.receive_json()["mood"] == "ordered"
        ws.receive_json()

        voice.transcribe.return_value = "A taco, please"
        assert client.post("/audio", headers=_HEADERS, content=b"\x00\x00").json() == {
            "transcript": "A taco, please",
        }
        assert ws.receive_json()["caption"] == "A taco, please"
        assert ws.receive_json()["mood"] == "idle"
        assert voice.transport.send.await_count == 2
        assert voice.transport.send.await_args.args[0].startswith("Please discard the cart")

        voice.summarize.return_value = Summary("Cart cleared.", "discarded", None, None, [], None)
        now = time.time()
        client.portal.call(voice.outbox.put_nowait, Reply("discarded", "The cart is empty.", now, now))
        state = ws.receive_json()
        assert (state["mood"], state["caption"]) == ("thinking", "A taco, please")
        voice.transport.send.assert_awaited_with("A taco, please", framing=framing(True))
    voice.transport.send_confirm.assert_not_awaited()


def test_result_timer_discards_while_tts_is_stalled(voice):
    client = voice.client
    started = asyncio.Event()
    release = asyncio.Event()

    async def synthesize(text):
        if text.startswith("Dry run:"):
            started.set()
            await release.wait()
        return voice.wav

    async def expire_result():
        now = voice.relay.clock()
        voice.relay.clock = lambda: now + 10
        async with asyncio.timeout(0.3):
            await voice.relay.handle_timer()

    voice.synthesize.side_effect = synthesize
    with client.websocket_connect(_WS) as ws:
        speech = present_cart(voice, ws)
        ws.send_json({"type": "speak_done", "id": speech["id"]})
        ws.send_json({"type": "confirm_hold", "id": speech["id"], "total": "$21.39"})
        assert ws.receive_json()["mood"] == "ordered"
        client.portal.call(started.wait)
        try:
            client.portal.call(expire_result)
            assert ws.receive_json()["mood"] == "idle"
            assert voice.transport.send.await_args.args[0].startswith("Please discard the cart")
        finally:
            client.portal.call(release.set)
        voice.transcribe.return_value = "Cancel"
        assert client.post("/audio", headers=_HEADERS, content=b"\x00\x00").status_code == 200
        assert ws.receive_json()["caption"] == "Cancel"
        assert client.get(f"/tts/{speech['id'] + 1}.wav", headers=_HEADERS).status_code == 404


def test_result_replay_wavs_are_unavailable_after_order_ends(voice):
    client = voice.client
    with client.websocket_connect(_WS) as ws:
        cart = present_cart(voice, ws)
        ws.send_json({"type": "speak_done", "id": cart["id"]})
        ws.send_json({"type": "confirm_hold", "id": cart["id"], "total": "$21.39"})
        assert ws.receive_json()["mood"] == "ordered"
        result = ws.receive_json()
        ws.send_json({"type": "tap"})
        assert ws.receive_json()["mood"] == "ordered"
        repeat = ws.receive_json()
        assert repeat["text"] == result["text"]
        assert client.get(repeat["audio_url"], headers=_HEADERS).status_code == 200

        ws.send_json({"type": "cancel"})
        assert ws.receive_json()["mood"] == "idle"
        for speech in (cart, result, repeat):
            assert client.get(speech["audio_url"], headers=_HEADERS).status_code == 404
        voice.transcribe.return_value = "A taco, please"
        assert client.post("/audio", headers=_HEADERS, content=b"\x00\x00").status_code == 200
        assert ws.receive_json()["caption"] == "A taco, please"
        voice.summarize.return_value = Summary("Cart cleared.", "discarded", None, None, [], None)
        now = time.time()
        client.portal.call(voice.outbox.put_nowait, Reply("discarded", "The cart is empty.", now, now))
        assert ws.receive_json()["mood"] == "thinking"
        assert client.get(repeat["audio_url"], headers=_HEADERS).status_code == 404


@pytest.mark.parametrize("voice", [False], indirect=True)
def test_dry_run_words_in_transcript_preserve_live_result(voice):
    client = voice.client
    with client.websocket_connect(_WS) as ws:
        cart = present_cart(voice, ws)
        ws.send_json({"type": "speak_done", "id": cart["id"]})
        ws.send_json({"type": "confirm_hold", "id": cart["id"], "total": "$21.39"})
        assert ws.receive_json()["caption"] == "Placing your order…"
        voice.summarize.return_value = Summary("Order placed.", "placed", None, None, [], "25 min")
        now = time.time()
        client.portal.call(voice.outbox.put_nowait, Reply("placed", "Order placed.", now, now))
        result = ws.receive_json()
        assert result["mood"] == "ordered"
        ws.receive_json()

        voice.transcribe.return_value = "dry run another taco"
        assert client.post("/audio", headers=_HEADERS, content=b"\x00\x00").status_code == 200
        caption = ws.receive_json()
        assert caption == {**result, "caption": "dry run another taco"}
        assert caption["dry_run"] is False
        assert client.portal.call(voice.relay.state_payload) == result
        voice.transport.send.assert_awaited_once()


def test_expired_wavs_are_removed_but_current_cart_stays_available(voice, monkeypatch):
    monkeypatch.setattr(server, "_TTS_TTL_SECONDS", 0)
    client = voice.client

    def wait_until_expired(path):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if client.get(path, headers=_HEADERS).status_code == 404:
                return
            time.sleep(0.025)
        pytest.fail(f"WAV still available after expiry: {path}")

    with client.websocket_connect(_WS) as ws:
        original = present_cart(voice, ws)["audio_url"]
        ws.send_json({"type": "tap"})
        assert ws.receive_json()["mood"] == "confirm"
        current = ws.receive_json()
        wait_until_expired(original)
        assert client.get(current["audio_url"], headers=_HEADERS).content == voice.wav

    with client.websocket_connect(_WS) as ws:
        assert ws.receive_json()["mood"] == "confirm"
        assert ws.receive_json() == current
        ws.send_json({"type": "cancel"})
        assert ws.receive_json()["mood"] == "thinking"
        wait_until_expired(current["audio_url"])


def test_busy_transcript_is_shown_and_gets_text_fallback_if_tts_fails(voice):
    client = voice.client
    voice.synthesize.side_effect = RuntimeError("provider failure")
    pcm = b"\x00\x00"

    with client.websocket_connect(_WS) as ws:
        assert ws.receive_json()["mood"] == "idle"
        assert client.post("/audio", headers=_HEADERS, content=pcm).status_code == 200
        assert ws.receive_json()["caption"] == "Two burritos"
        assert ws.receive_json()["mood"] == "thinking"
        voice.transcribe.return_value = "Add fries"
        response = client.post("/audio", headers=_HEADERS, content=pcm)
        assert response.json() == {"transcript": "Add fries"}
        assert ws.receive_json()["caption"] == "Add fries"
        assert ws.receive_json()["mood"] == "thinking"
        assert ws.receive_json() == {
            "type": "speak", "id": 1, "text": "Devin's still working on it.", "audio_url": None
        }
    voice.transport.send.assert_awaited_once_with("Two burritos", framing=framing(True))


def test_static_cookie_uses_hmac(voice):
    client = voice.client
    page = client.get(f"/?token={_SECRET}")
    assert page.status_code == 200 and page.text == "Busy Beaver"
    assert client.cookies.get("beaver_token") == _COOKIE
    assert client.get("/").status_code == 200
    assert "set-cookie" not in client.get("/?token=wrong", headers=_HEADERS).headers
    client.cookies.clear()
    assert client.get("/").status_code == 401
    assert client.get("/", headers={"Cookie": f"beaver_token={_SECRET}"}).status_code == 401


def test_cookie_and_query_token_never_authorize_audio_or_tts(voice):
    client = voice.client
    assert client.get(f"/?token={_SECRET}").status_code == 200
    assert client.post("/audio", content=b"\x00\x00").status_code == 401
    assert client.post(f"/audio?token={_SECRET}", content=b"\x00\x00").status_code == 401
    assert client.get(f"/tts/1.wav?token={_SECRET}").status_code == 401
    assert client.get("/tts/1.wav", headers={"X-Beaver-Token": _COOKIE}).status_code == 401
    assert client.head(f"/?token={_SECRET}").status_code == 401
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/ws?token={_COOKIE}"):
            pytest.fail("WebSocket accepted the static cookie value")
    assert exc.value.code == 4401
    voice.transcribe.assert_not_awaited()
