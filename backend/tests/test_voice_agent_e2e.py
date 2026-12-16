import asyncio
import threading
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

from fastapi.testclient import TestClient

import serve
import server
from config import Config
from llm import Item, Summary
from order import OrderRelay
from speech import TextToSpeech, _wav
from tests.test_agent import FakeClient, chunk
from transport import Reply, framing


_PCM = b"\x01\x00" * 1_600  # 100 ms at 16 kHz.
_CHAT = "Can you hear me?"
_FOOD = "Find me a burrito, please."


def push_to_talk(ws, turn, transcript):
    ws.send_json({"type": "ptt_start", "turn": turn})
    for _ in range(3):
        ws.send_bytes(_PCM)
    ws.send_json({"type": "ptt_end", "turn": turn})
    assert ws.receive_json() == {"type": "transcript", "turn": turn, "text": transcript}


def receive_speech(ws, header, *, text, source, alert):
    speak_id = header["id"]
    assert header == {
        "type": "speak", "id": speak_id, "text": text, "stream": True,
        "audio_url": None, "source": source, "alert": alert,
    }
    assert ws.receive_bytes() == speak_id.to_bytes(4, "little") + _PCM
    assert ws.receive_json() == {"type": "speak_end", "id": speak_id}
    return speak_id


def test_stream_conversation_through_dry_run_checkout(tmp_path, monkeypatch):
    cfg = Config("", "", "", "fixture", "test-key", secret="voice-test",
                 orders_log=tmp_path / "orders.jsonl", turn_quiet_seconds=0)
    assert cfg.dry_run
    provider = FakeClient(chunk("Yes, "), chunk("I can hear you!"))
    stt = SimpleNamespace(transcribe=AsyncMock())
    tts = TextToSpeech(provider)
    tts.synthesize = AsyncMock(return_value=_wav(_PCM))

    async def stream_speech(client, text, *, model, voice):
        assert client is provider
        yield _PCM

    monkeypatch.setattr(server, "stream_speech", stream_speech)
    transcripts = iter([_CHAT, _FOOD, ""])
    waiting_for_cart = asyncio.Event()

    class Transcriber:
        def __init__(self, api_key, *, fallback):
            assert api_key == cfg.openai_api_key and fallback is stt
            self.text = next(transcripts)
            self.frames = []

        async def start(self):
            pass

        def feed(self, pcm):
            self.frames.append(pcm)
            if self.text == "" and len(self.frames) == 3:
                waiting_for_cart.set()

        async def finish(self):
            assert self.frames == [_PCM] * 3
            return self.text

        async def abort(self):
            pass

    monkeypatch.setattr(serve, "StreamingTranscriber", Transcriber)

    async def replies():
        await waiting_for_cart.wait()
        now = time.time()
        yield Reply("cart", "One burrito.\nFINAL TOTAL: $8.50", now, now)

    child_working = asyncio.Event()

    async def progress():
        await child_working.wait()
        yield "Cart is ready. FINAL TOTAL: $30.00"
        yield "It came to twelve fifty."
        yield "Found a burrito at Demo Burrito Bar. We sent it to the kitchen."

    ack_received = asyncio.Event()

    async def send(text, *, framing):
        await ack_received.wait()

    transport = SimpleNamespace(send=AsyncMock(side_effect=send), send_confirm=AsyncMock(),
                                replies=replies, progress=progress)
    summary = Summary("Cart ready.", "cart", Decimal("8.50"), "$8.50", [Item("burrito", 1)], None)
    summarizer = SimpleNamespace(summarize=AsyncMock(return_value=summary))
    app = serve.build_app(cfg, transport, summarizer, stt, tts, openai=provider)

    # Wait for the relay's speak callback to finish *during* the third press.
    # Its state frame alone can arrive before the conversation has queued speech.
    emit = app.state.emit
    cart_seen = threading.Event()
    progress_seen = threading.Event()

    async def observed_emit(msg):
        await emit(msg)
        if msg["type"] == "speak":
            cart_seen.set()
        if msg["type"] == "state" and msg["caption"] == "Found Demo Burrito Bar.":
            progress_seen.set()

    app.state.emit = observed_emit
    with (
        patch.object(OrderRelay, "handle_text", autospec=True, side_effect=OrderRelay.handle_text) as handle_text,
        TestClient(app) as client,
        client.websocket_connect("/ws?token=voice-test") as ws,
    ):
        assert ws.receive_json()["mood"] == "idle"
        ws.send_json({"type": "hello", "stream": True})
        push_to_talk(ws, 1, _CHAT)
        chat = receive_speech(ws, ws.receive_json(), text="Yes, I can hear you!", source="agent", alert=False)
        assert chat == 1_000_000
        ws.send_json({"type": "speak_done", "id": chat})
        handle_text.assert_not_awaited()
        transport.send.assert_not_awaited()

        provider.chunks = [chunk(name="ask_devindash", arguments='{"request":"a burrito"}')]
        push_to_talk(ws, 2, _FOOD)
        ack = receive_speech(ws, ws.receive_json(), source="agent", alert=False,
                             text="Got it, let me check with DoorDash.")
        assert ack == chat + 1
        client.portal.call(ack_received.set)
        assert ws.receive_json()["mood"] == "thinking"
        handle_text.assert_awaited_once_with(ANY, _FOOD)
        transport.send.assert_awaited_once_with(_FOOD, framing=framing(True))
        # The acknowledgment is still playing. Child progress can update the caption,
        # and only the subsequent Bot reply can supply a total and present the cart.
        client.portal.call(child_working.set)
        assert progress_seen.wait(3), "Relay failed to emit the child progress caption"
        progress_state = ws.receive_json()
        assert (progress_state["mood"], progress_state["caption"], progress_state["total"]) == (
            "thinking", "Found Demo Burrito Bar.", None,
        )
        ws.send_json({"type": "speak_done", "id": ack})

        ws.send_json({"type": "ptt_start", "turn": 3})
        for _ in range(3):
            ws.send_bytes(_PCM)
        assert cart_seen.wait(3), "Relay failed to present the cart during the hold"
        state = ws.receive_json()
        assert (state["mood"], state["total"]) == ("confirm", "$8.50")
        ws.send_json({"type": "ptt_end", "turn": 3})
        assert ws.receive_json() == {"type": "transcript", "turn": 3, "text": ""}
        cart = receive_speech(ws, ws.receive_json(), source="relay", alert=True,
                              text="One burrito, $8.50 total. Hold the button to order.")
        assert 0 < cart < chat

        ws.send_json({"type": "speak_done", "id": cart})
        ws.send_json({"type": "confirm_hold", "id": cart, "total": state["total"]})
        result = ws.receive_json()
        assert (result["mood"], result["dry_run"], result["caption"]) == (
            "ordered", True, "Dry run, nothing ordered",
        )
        receive_speech(ws, ws.receive_json(), source="relay", alert=True,
                       text="Dry run: I'd have ordered for $8.50. Nothing was sent.")
    transport.send.assert_awaited_once_with(_FOOD, framing=framing(True))
    transport.send_confirm.assert_not_awaited()
