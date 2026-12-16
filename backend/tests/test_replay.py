"""Replay real DevinDash message shapes through the M1 relay."""
import asyncio
import json
from contextlib import aclosing, asynccontextmanager, suppress
from decimal import Decimal
from pathlib import Path

import pytest

from config import Config
from order import OrderRelay
from tests.fixture_transport import FixtureSummarizer, FixtureTransport
from transport import framing
from turns import TurnBuffer, pump


_FIXTURES = Path(__file__).with_name("fixtures")
_DISCARD = "Please discard the cart and remove everything from it. Do not place any order."


class Replay:
    def __init__(self, fixture_name, tmp_path):
        self.fixture = json.loads((_FIXTURES / fixture_name).read_text(encoding="utf-8"))
        self.log_path = tmp_path / "orders.jsonl"
        self.now = 100.0
        self.groups: asyncio.Queue[str] = asyncio.Queue()
        self.messages: list[dict] = []
        cfg = Config(
            devin_api_key="",
            devin_org_id="",
            devin_base_url="",
            devin_bot_session_id="fixture",
            openai_api_key=None,
            llm_model="gpt-6-luna",
            secret="fixture",
            dry_run=True,
            max_order_total=Decimal("40"),
            port=8787,
            orders_log=str(self.log_path),
            poll_seconds=1.0,
        )

        async def tick(_delay):
            await asyncio.sleep(0.001)

        self.transport = FixtureTransport(self.fixture, self.log_path, clock=self.clock, sleep=tick)
        self.turns = TurnBuffer()
        self.relay = OrderRelay(
            cfg, self.transport, FixtureSummarizer(self.fixture), self.turns, self.emit, self.clock
        )

    def clock(self):
        return self.now

    async def emit(self, msg):
        self.messages.append(msg)

    async def handle_group(self, text, new_text):
        await self.relay.handle_group(text, new_text)
        self.groups.put_nowait(text)

    async def next_group(self):
        async with asyncio.timeout(1):
            while self.groups.empty():
                self.now += 0.5
                await asyncio.sleep(0.005)
        return self.groups.get_nowait()

    async def request_cart(self):
        await self.relay.handle_text(self.fixture["request"])
        await self.next_group()
        assert self.relay.state_payload()["mood"] == "thinking"
        assert self.last_speech()["text"] == self.fixture["turns"][0][0]["summary"]["spoken"]
        await self.next_group()
        return self.last_speech()

    def last_speech(self):
        index = next(
            i for i in reversed(range(len(self.messages))) if self.messages[i]["type"] == "speak"
        )
        assert index > 0
        assert self.messages[index - 1]["type"] == "state"
        speech = self.messages[index]
        assert speech["audio_url"] is None
        return speech

    def audit(self):
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def confirms(self):
        return [entry for entry in self.audit() if entry["kind"] == "confirm"]


@asynccontextmanager
async def replaying(fixture_name, tmp_path):
    replay = Replay(fixture_name, tmp_path)
    task = asyncio.create_task(
        pump(
            replay.transport.replies(), replay.turns, replay.handle_group,
            clock=replay.clock, tick=0.001, on_reply=replay.relay.on_reply,
        )
    )
    try:
        yield replay
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def test_dry_run_result_expires_and_discards_silently(tmp_path):
    async def check():
        async with replaying("burrito.json", tmp_path) as replay:
            relay = replay.relay
            presentation = await replay.request_cart()
            state = relay.state_payload()
            assert state["mood"] == "confirm"
            assert state["items_count"] == 1
            assert state["total"] == "$21.39"
            assert state["store"] == "Demo Taqueria"
            assert state["items"] == ["1× squash and pinto bean burrito"]
            assert state["eta"] == "30–40 min"
            assert presentation["text"] == (
                "One squash and pinto bean burrito from Demo Taqueria, "
                "$21.39 total, arriving in 30–40 min. Hold the button to order."
            )

            hold = {"type": "confirm_hold", "id": presentation["id"], "total": state["total"]}
            await relay.handle_client(hold)
            await relay.handle_client({"type": "speak_done", "id": presentation["id"] + 1})
            await relay.handle_client(hold)
            assert replay.confirms() == []

            await relay.handle_client({"type": "speak_done", "id": presentation["id"]})
            await relay.handle_client(hold)
            await relay.handle_client(hold)
            assert [(entry["dry_run"], entry["total"]) for entry in replay.confirms()] == [
                (True, "21.39")
            ]

            replay.now += 9
            await relay.handle_timer()
            assert relay.state_payload()["mood"] == "ordered"
            assert len(replay.transport.sent) == 1
            replay.now += 1
            await relay.handle_timer()
            assert relay.state_payload() == {
                "type": "state", "mood": "idle", "caption": "", "items_count": 0,
                "total": None, "eta": None, "store": None, "items": [], "dry_run": False,
            }
            message_count = len(replay.messages)
            assert "I'll remove" in await replay.next_group()
            assert "cart discarded" in await replay.next_group()
            assert len(replay.messages) == message_count
            assert replay.transport.sent == [f"{framing(True)}\n\n{replay.fixture['request']}", _DISCARD]
            assert [entry["kind"] for entry in replay.audit()] == ["sent", "cart", "confirm", "sent"]

    asyncio.run(check())


def test_split_cart_keeps_the_details_and_can_be_confirmed(tmp_path):
    async def check():
        async with replaying("split-cart.json", tmp_path) as replay:
            relay = replay.relay
            await relay.handle_text(replay.fixture["request"])
            await replay.next_group()
            partial = await replay.next_group()
            assert "Demo Taqueria" in partial and "FINAL TOTAL" not in partial
            assert relay.presentation_id is None

            full = await replay.next_group()
            assert full == partial + "\nFINAL TOTAL: $21.39"
            state = relay.state_payload()
            assert (state["store"], state["items"], state["eta"], state["total"]) == (
                "Demo Taqueria", ["1× squash and pinto bean burrito"], "30–40 min", "$21.39",
            )
            presentation_id = replay.last_speech()["id"]
            await relay.handle_client({"type": "speak_done", "id": presentation_id})
            await relay.handle_client({"type": "confirm_hold", "id": presentation_id, "total": state["total"]})
            assert relay.state_payload()["mood"] == "ordered"
            assert [entry["total"] for entry in replay.confirms()] == ["21.39"]

    asyncio.run(check())


def test_changed_total_requires_new_speech_and_hold_after_dry_run(tmp_path):
    async def check():
        async with replaying("changed-total.json", tmp_path) as replay:
            relay = replay.relay
            original = await replay.request_cart()
            hold = {"type": "confirm_hold", "id": original["id"], "total": "$21.39"}
            original_done = {"type": "speak_done", "id": original["id"]}
            await relay.handle_client(original_done)
            await relay.handle_client(hold)

            await replay.next_group()
            updated = replay.last_speech()
            assert relay.state_payload()["mood"] == "confirm"
            assert relay.state_payload()["total"] == "$23.39"
            assert updated["id"] != original["id"]
            assert "$23.39 total" in updated["text"]
            await relay.handle_client(original_done)
            await relay.handle_client(hold)
            assert [entry["total"] for entry in replay.confirms()] == ["21.39"]

            await relay.handle_client({"type": "speak_done", "id": updated["id"]})
            await relay.handle_client({"type": "confirm_hold", "id": updated["id"], "total": "$23.39"})
            assert [entry["total"] for entry in replay.confirms()] == ["21.39", "23.39"]
            assert len(replay.transport.sent) == 1

    asyncio.run(check())


def test_over_cap_never_arms(tmp_path):
    async def check():
        async with replaying("over-cap.json", tmp_path) as replay:
            relay = replay.relay
            warning = await replay.request_cart()
            assert "$46.10" in warning["text"]
            assert "Confirm it in the Devin app." in warning["text"]
            assert all(msg.get("mood") != "confirm" for msg in replay.messages)

            await relay.handle_client({"type": "speak_done", "id": warning["id"]})
            await relay.handle_client({"type": "confirm_hold", "id": warning["id"], "total": "$46.10"})
            assert replay.confirms() == []
            assert len(replay.transport.sent) == 1

    asyncio.run(check())


@pytest.mark.parametrize("has_checkout_reply", [True, False], ids=["with-reply", "no-next-turn"])
def test_fixture_confirm_preserves_pending_replies(tmp_path, has_checkout_reply):
    async def check():
        now = 100.0
        script = {"turns": [[
            {"after": 0, "replies": ["FINAL TOTAL: $21.39"]},
            {"after": 5, "replies": ["The burrito is prepared excluding onions."]},
        ]]}
        if has_checkout_reply:
            script["turns"].append([{"after": 0, "replies": ["Order placed."]}])
        transport = FixtureTransport(script, tmp_path / "orders.jsonl", clock=lambda: now)
        async with aclosing(transport.replies()) as replies:
            await transport.send("Dinner")
            assert (await anext(replies)).text == "FINAL TOTAL: $21.39"
            await transport.send_confirm(Decimal("21.39"))
            if has_checkout_reply:
                assert (await anext(replies)).text == "Order placed."
            now += 5
            assert (await anext(replies)).text == "The burrito is prepared excluding onions."

    asyncio.run(asyncio.wait_for(check(), timeout=1))


def test_looped_fixture_replays_the_script_for_the_next_order(tmp_path):
    import asyncio, json
    from pathlib import Path
    from fixture_transport import FixtureTransport
    fixture = json.loads((Path(__file__).parent / "fixtures" / "burrito.json").read_text())
    async def run():
        transport = FixtureTransport(fixture, tmp_path / "orders.jsonl", clock=lambda: 0.0, loop=True)
        for _ in range(len(fixture["turns"]) + 1):
            await transport.send("hello")
        return list(transport._pending)
    pending = asyncio.run(run())
    assert [replies for _, replies in pending] == [group["replies"] for group in fixture["turns"][0]]
