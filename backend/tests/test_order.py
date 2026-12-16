import asyncio
import json
import time
from collections import deque
from contextlib import suppress
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import llm
import order
import transport
from config import Config
from order import OrderRelay
from server import create_app
from turns import TurnBuffer, pump


from llm import Item, Summary


class FakeTransport:
    def __init__(self, log_path):
        self.log_path = log_path
        self.sent = []
        self.confirms = []

    async def send(self, text, framing=None):
        self.sent.append((text, framing))
        full_text = f"{framing}\n\n{text}" if framing is not None else text
        transport.audit(self.log_path, "sent", text=full_text)

    async def send_confirm(self, total):
        await asyncio.sleep(0)
        self.confirms.append(total)
        transport.audit(self.log_path, "confirm_sent", text=f"CONFIRM ORDER ${total:.2f}")


class FakeSummarizer:
    def __init__(self):
        self.summaries = deque()

    async def summarize(self, devin_text):
        return self.summaries.popleft()


class RecordingTurns(TurnBuffer):
    def __init__(self):
        super().__init__()
        self.begun = []

    def begin(self, now):
        super().begin(now)
        self.begun.append(now)


class FakeClock:
    now = 100.0

    def __call__(self):
        return self.now


class Scenario:
    def __init__(self, log_path, dry_run):
        self.cfg = Config(
            "", "", "", "fixture", None, dry_run=dry_run, orders_log=log_path,
            verbatim_short_replies=False,
        )
        self.transport = FakeTransport(log_path)
        self.summarizer = FakeSummarizer()
        self.turns = RecordingTurns()
        self.clock = FakeClock()
        self.messages = []
        self.relay = OrderRelay(
            self.cfg, self.transport, self.summarizer, self.turns, self.emit, self.clock
        )

    async def emit(self, msg):
        self.messages.append(msg)

    async def group(self, kind, spoken, *, eta=None):
        self.summarizer.summaries.append(
            Summary(spoken=spoken, kind=kind, total=None, total_text=None, items=[], eta=eta)
        )
        await self.relay.handle_group(spoken)

    async def cart(self, amount="21.39", *, verified=True, quantity=2, store=None, eta=None):
        spoken = "There are burritos in your cart."
        total_text = f"${amount}"
        self.summarizer.summaries.append(
            Summary(
                spoken=spoken,
                kind="cart",
                total=Decimal(amount),
                total_text=total_text,
                items=[] if quantity is None else [Item(name="Burrito", quantity=quantity)],
                eta=eta,
                store=store,
            )
        )
        raw = f"FINAL TOTAL: {total_text}" if verified else f"Subtotal: {total_text} before tip."
        await self.relay.handle_group(raw)
        return self.messages[-1]["id"]

    async def acknowledge(self, speak_id):
        await self.relay.handle_client({"type": "speak_done", "id": speak_id})

    async def hold(self, speak_id=None):
        if speak_id is None:
            speak_id = next(msg["id"] for msg in reversed(self.messages) if msg["type"] == "speak")
        await self.relay.handle_client({
            "type": "confirm_hold", "id": speak_id, "total": self.relay.state_payload()["total"],
        })

    def audit_records(self):
        return [json.loads(line) for line in self.cfg.orders_log.read_text().splitlines()]


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    if not hasattr(llm, "verified_total"):
        def stub_verified_total(text, summary):
            if summary.kind == "cart" and f"FINAL TOTAL: {summary.total_text}" in text.splitlines():
                return summary.total

        monkeypatch.setattr(llm, "verified_total", stub_verified_total, raising=False)

    if not hasattr(transport, "framing"):
        monkeypatch.setattr(transport, "framing", lambda dry: f"Test framing, dry_run={dry}", raising=False)

    if not hasattr(transport, "audit"):
        def stub_audit(path, kind, **fields):
            record = {"ts": time.time(), "kind": kind, **fields}
            with path.open("a", encoding="utf-8") as log:
                log.write(json.dumps(record, default=str) + "\n")

        monkeypatch.setattr(transport, "audit", stub_audit, raising=False)

    return lambda dry_run=True: Scenario(tmp_path / "orders.jsonl", dry_run)


@pytest.mark.parametrize(("reply", "mood"), [
    ("Sure. Chicken or beef?", "idle"),
    ("I'll check. Give me a moment.", "thinking"),
    ("Would you like a replacement?", "idle"),
    ("x" * 200, "thinking"),
])
def test_verbatim_short_reply_only_speaks_the_latest_group(scenario, reply, mood):
    async def check():
        run = scenario()
        run.cfg.verbatim_short_replies = True
        summarize = run.relay.summarizer.summarize = AsyncMock()
        await run.relay.handle_text("Dinner")
        await run.relay.handle_group(f"Earlier status.\n{reply}", reply)
        summarize.assert_not_awaited()
        assert run.messages[-1]["text"] == reply
        assert run.relay.state_payload()["mood"] == mood
        assert run.relay.presentation_id is None

    asyncio.run(check())


@pytest.mark.parametrize(("context", "reply", "enabled"), [
    ("Earlier status.", "x" * 201, True),
    ("Earlier status.", "One. Two. Three?", True),
    ("Earlier status.", "One.Two.Three?", True),
    ("Earlier status.", "It may be $20.", True),
    ("Earlier status.", "FINAL TOTAL: 21.39", True),
    ("Earlier status.", "Your cart is ready.", True),
    ("Earlier status.", "I emptied your basket", True),
    ("Earlier status.", "The order went through", True),
    ("Earlier status.", "It WENT THROUGH.", True),
    ("Earlier status.", "I'm charging it.", True),
    ("Earlier status.", "It'll take 20 minutes.", True),
    ("FINAL TOTAL: $21.39", "I updated the options.", True),
    ("Earlier status.", "Chicken or beef?", False),
])
def test_non_verbatim_replies_summarize_the_whole_turn(scenario, context, reply, enabled):
    async def check():
        run = scenario()
        run.cfg.verbatim_short_replies = enabled
        summarize = run.relay.summarizer.summarize = AsyncMock(
            return_value=Summary("Summarized.", "status", None, None, [], None)
        )
        await run.relay.handle_text("Dinner")
        turn_text = f"{context}\n{reply}"
        await run.relay.handle_group(turn_text, reply)
        summarize.assert_awaited_once_with(turn_text)
        assert run.messages[-1]["text"] == "Summarized."

    asyncio.run(check())


def test_checkout_question_is_verified_and_spoken_yes_is_not_forwarded(scenario):
    async def check():
        run = scenario(dry_run=False)
        run.cfg.verbatim_short_replies = True
        reply = "One burrito, total 21.39 USD. Shall I submit it?"
        summarize = run.relay.summarizer.summarize = AsyncMock(return_value=Summary(
            "Your burrito is ready.", "cart", Decimal("21.39"), "21.39 USD",
            [Item("Burrito", 1)], None,
        ))
        await run.relay.handle_text("One burrito")
        await run.relay.handle_group(reply)
        await run.relay.handle_text("yes")

        summarize.assert_awaited_once_with(reply)
        assert run.messages[-1]["text"] == "Your burrito is ready."
        assert run.audit_records()[-1]["verified_total"] is None
        assert run.relay.presentation_id is None
        assert len(run.transport.sent) == 1
        assert run.transport.confirms == []

    asyncio.run(check())


@pytest.mark.parametrize("state", ["cart", "checkout", "discard", "dry-run"])
def test_transaction_states_summarize_short_replies(scenario, state):
    async def check():
        run = scenario(dry_run=state == "dry-run")
        run.cfg.verbatim_short_replies = True
        await run.relay.handle_text("Dinner")
        if state == "discard":
            await run.relay.handle_text("cancel")
        else:
            await run.acknowledge(await run.cart())
            if state != "cart":
                await run.hold()

        summarize = run.relay.summarizer.summarize = AsyncMock(
            return_value=Summary("Summarized.", "status", None, None, [], None)
        )
        await run.relay.handle_group("One moment.")
        summarize.assert_awaited_once_with("One moment.")
        assert run.relay.presentation_id is None

    asyncio.run(check())


def test_first_request_is_framed_and_question_answer_is_verbatim(scenario):
    run = scenario()

    async def check():
        await run.relay.handle_text("Find me a burrito")
        assert run.transport.sent == [("Find me a burrito", transport.framing(True))]
        assert run.turns.begun == [100.0]
        await run.group("status", "I'm looking for burritos.")
        assert run.messages[-2]["mood"] == "thinking"
        assert run.messages[-1]["text"] == "I'm looking for burritos."
        await run.relay.handle_text("Start a second order")
        assert len(run.transport.sent) == 1

        await run.group("question", "Chicken or veggie?")
        assert run.messages[-2]["mood"] == "idle"
        assert run.messages[-1]["text"] == "Chicken or veggie?"
        run.clock.now += 7
        await run.relay.handle_text("  Chicken, please.  ")
        assert run.transport.sent[-1] == ("  Chicken, please.  ", None)
        assert run.turns.begun == [100.0, 107.0]

    asyncio.run(check())


def test_dry_run_arms_only_on_matching_speak_done_and_audits_once(scenario):
    run = scenario()

    async def check():
        await run.relay.handle_text("Two burritos")
        speak_id = await run.cart(store="Demo Taqueria", eta="30–40 min")
        speech = "2 Burrito from Demo Taqueria, $21.39 total, arriving in 30–40 min. Hold the button to order."
        assert run.messages[-2] == {
            "type": "state",
            "mood": "confirm",
            "caption": speech,
            "items_count": 2,
            "total": "$21.39",
            "eta": "30–40 min",
            "store": "Demo Taqueria",
            "items": ["2× Burrito"],
            "dry_run": False,
        }
        assert run.messages[-1] == {"type": "speak", "id": speak_id, "text": speech, "audio_url": None}
        await run.hold()
        await run.relay.handle_client({"type": "speak_done"})
        await run.acknowledge(speak_id + 1)
        await run.hold()
        assert [record["kind"] for record in run.audit_records()] == ["sent", "cart"]

        await run.acknowledge(speak_id)
        await run.hold()
        assert run.messages[-1]["text"] == "Dry run: I'd have ordered from Demo Taqueria for $21.39. Nothing was sent."
        assert run.messages[-2] == {
            "type": "state", "mood": "ordered", "caption": "Dry run, nothing ordered",
            "items_count": 2, "total": "$21.39", "eta": "30–40 min",
            "store": "Demo Taqueria", "items": ["2× Burrito"], "dry_run": True,
        }
        await run.hold()
        assert run.transport.confirms == []
        sent, cart, confirm = run.audit_records()
        assert sent["text"] == f"{transport.framing(True)}\n\nTwo burritos"
        assert cart["kind"] == "cart" and cart["total"] == cart["verified_total"] == "21.39"
        assert cart["total_text"] == "$21.39"
        assert cart["items"] == [{"name": "Burrito", "quantity": 2}]
        assert confirm["kind"] == "confirm" and confirm["dry_run"] is True and confirm["total"] == "21.39"

    asyncio.run(check())


def test_live_hold_sends_once_and_placed_group_ends_order(scenario):
    run = scenario(dry_run=False)

    async def check():
        await run.relay.handle_text("Two burritos")
        await run.acknowledge(await run.cart(store="Demo Taqueria", eta="30–40 min"))
        run.clock.now += 1
        await asyncio.gather(run.hold(), run.hold())
        assert run.transport.confirms == [Decimal("21.39")]
        assert run.relay.state_payload()["mood"] == "thinking"
        assert run.relay.state_payload()["caption"] == "Placing your order…"
        assert run.turns.begun == [100.0, 101.0]
        assert [record["kind"] for record in run.audit_records()] == ["sent", "cart", "confirm", "confirm_sent"]

        await run.group("status", "I'm checking out.")
        await run.cart()
        await run.hold()
        await run.cart("22.39")
        await run.hold()
        assert run.transport.confirms == [Decimal("21.39")]

        await run.group("placed", "Devin finished.", eta="30 minutes")
        assert run.relay.state_payload() == {
            "type": "state", "mood": "ordered", "caption": "Ordered",
            "items_count": 2, "total": "$21.39", "eta": "30 minutes",
            "store": "Demo Taqueria", "items": ["2× Burrito"], "dry_run": False,
        }
        assert run.messages[-1]["text"] == "Ordered from Demo Taqueria. Arriving in 30 minutes."
        run.clock.now += 9.9
        await run.relay.handle_timer()
        assert run.relay.state_payload()["mood"] == "ordered"
        run.clock.now += 0.1
        await run.relay.handle_timer()
        assert run.relay.state_payload() == {
            "type": "state", "mood": "idle", "caption": "", "items_count": 0,
            "total": None, "eta": None, "store": None, "items": [], "dry_run": False,
        }
        await run.relay.handle_text("A second order")
        assert run.transport.sent[-1] == ("A second order", transport.framing(False))
        await run.acknowledge(await run.cart())
        await run.hold()
        assert run.transport.confirms == [Decimal("21.39")] * 2

    asyncio.run(check())


def test_cart_display_limits_lines_and_keeps_full_count(scenario):
    run = scenario()

    async def check():
        await run.relay.handle_text("Dinner")
        items = [Item("Taco", 2), Item("Chips", 1), Item("Salsa", 1), Item("Water", 1), Item("Flan", 1)]
        run.summarizer.summaries.append(Summary(
            "Cart ready.", "cart", Decimal("21.39"), "$21.39", items, None,
        ))
        await run.relay.handle_group("FINAL TOTAL: $21.39")
        state = run.relay.state_payload()
        assert state["items"] == ["2× Taco", "1× Chips", "1× Salsa", "+2 more"]
        assert state["items_count"] == 6
        assert "one Flan" in run.messages[-1]["text"]

    asyncio.run(check())


def test_approval_expires_at_sixty_seconds_then_tap_requires_new_ack(scenario):
    run = scenario(dry_run=False)

    async def check():
        await run.relay.handle_text("A burrito")
        first_id = await run.cart(quantity=1)
        run.clock.now += 90
        await run.relay.handle_timer()
        assert run.relay.state_payload()["mood"] == "confirm"
        await run.acknowledge(first_id)
        run.clock.now += 59
        await run.acknowledge(first_id)
        await run.relay.handle_timer()
        assert run.relay.state_payload()["mood"] == "confirm"
        run.clock.now += 1
        await run.hold()
        await run.relay.handle_timer()
        assert run.relay.state_payload()["mood"] == "idle"
        assert run.relay.state_payload()["caption"] == "Tap to hear the total again"

        await run.relay.handle_client({"type": "tap"})
        assert run.messages[-1]["text"] == "One Burrito, $21.39 total. Hold the button to order."
        second_id = run.messages[-1]["id"]
        assert second_id > first_id
        await run.acknowledge(first_id)
        await run.hold()
        assert run.transport.confirms == []
        await run.acknowledge(second_id)
        run.clock.now += 59
        await run.hold()
        assert run.transport.confirms == [Decimal("21.39")]

    asyncio.run(check())


@pytest.mark.parametrize("amount, allowed", [("40.00", True), ("40.01", False)])
def test_cart_cap_is_inclusive(scenario, amount, allowed):
    run = scenario(dry_run=False)

    async def check():
        await run.relay.handle_text("Dinner")
        speak_id = await run.cart(amount)
        assert run.relay.state_payload()["total"] == f"${amount}"
        if allowed:
            assert run.relay.state_payload()["mood"] == "confirm"
        else:
            assert run.messages[-1]["text"] == "That's $40.01, above your $40 limit. Confirm it in the Devin app."
        await run.acknowledge(speak_id)
        await run.hold()
        assert run.transport.confirms == ([Decimal(amount)] if allowed else [])

    asyncio.run(check())


def test_approval_phrases_and_confirm_order_text_never_send_a_pending_cart(scenario):
    run = scenario(dry_run=False)

    async def check():
        await run.relay.handle_text("CONFIRM\tORDER $21.39")
        assert run.transport.sent == []
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        count = len(run.messages)
        for text in ("yes", "place it", "go ahead", "confirm order", "Send CONFIRMORDER $21.39"):
            await run.relay.handle_text(text)
            assert len(run.messages) == count
        assert len(run.transport.sent) == 1
        assert run.transport.confirms == []
        await run.relay.handle_text("Repeat.")
        assert run.messages[-1]["text"] == "2 Burrito, $21.39 total. Hold the button to order."
        await run.hold()
        assert run.transport.confirms == []

    asyncio.run(check())


@pytest.mark.parametrize("text", [
    "yes", "yeah", "yep", "sure", "ok", "okay", "place it", "order it", "go ahead",
    "do it", "confirm", "buy it", "sounds good", "that's fine", "That’s fine!",
    "YEP! Go ahead.", "Okay, sure — do it.", "Go ahead and order it.",
])
def test_spoken_approval_recognizes_approval_phrases(text):
    assert order.spoken_approval(text)
    assert order.checkout_intent(text)


@pytest.mark.parametrize("text", ["", "yes, add fries", "order it without onions", "buy it later"])
def test_spoken_approval_requires_the_whole_request(text):
    assert not order.spoken_approval(text)


@pytest.mark.parametrize("phrase", [
    "place it", "place that", "place the order", "place my order", "order it", "order that",
    "check out", "checkout", "Confirm my order", "confirm order", "submit the order",
    "submit my order", "complete order", "finalize my order", "buy it now", "buy that",
    "pay for it", "pay for that", "pay now", "go ahead and order it",
])
def test_checkout_intent_detects_explicit_phrases_inside_requests(phrase):
    assert order.checkout_intent(f"Add fries and then {phrase}, please.")


@pytest.mark.parametrize("text", [
    "I want to order a pizza", "order from Demo Roast", "can you order me lunch",
    "yes, add fries", "replace the order of the toppings", "order Italian food",
])
def test_checkout_intent_allows_food_requests(text):
    assert not order.checkout_intent(text)


@pytest.mark.parametrize("answer", ["yes", "okay", "go ahead"])
def test_no_pending_cart_blocks_explicit_checkout_and_accepts_bare_answers(scenario, answer):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        await run.relay.handle_text("Add fries and then place it.")
        assert run.messages[-2]["mood"] == "thinking"
        assert run.messages[-1]["text"] == "Only the hold button can place an order."
        await run.group("question", "Would you like fries with that?")
        await run.relay.handle_text("go ahead and order it")
        assert run.messages[-2]["mood"] == "idle"
        assert run.messages[-1]["text"] == "Only the hold button can place an order."
        await run.relay.handle_text(answer)
        assert run.transport.sent == [("Dinner", transport.framing(False)), (answer, None)]
        assert run.transport.confirms == []

    asyncio.run(check())


def test_explicit_checkout_cannot_be_queued_during_a_dry_run_result_or_discard(scenario):
    async def check():
        run = scenario()
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        await run.hold()
        await run.relay.handle_text("Place the order.")
        assert run.messages[-1]["text"] == "Only the hold button can place an order."
        assert run.relay.state_payload()["mood"] == "ordered"
        assert len(run.transport.sent) == 1
        run.clock.now += 10
        await run.relay.handle_timer()
        await run.relay.handle_text("Check out.")
        assert run.messages[-1]["text"] == "Only the hold button can place an order."
        await run.group("discarded", "The cart is empty.")
        assert len(run.transport.sent) == 2
        assert run.transport.sent[-1][0].startswith("Please discard the cart")

    asyncio.run(check())


@pytest.mark.parametrize("text", ["Okay, sounds good!", "Confirm my order", "Add fries and then place it."])
def test_checkout_intent_keeps_the_armed_cart_and_sends_nothing(scenario, text):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        cart_id = await run.cart()
        await run.acknowledge(cart_id)
        count = len(run.messages)

        await run.relay.handle_text(text)
        assert len(run.messages) == count  # the Conversation speaks the hold reminder
        assert run.relay.presentation_id == cart_id
        assert run.transport.sent == [("Dinner", transport.framing(False))]
        assert run.transport.confirms == []

    asyncio.run(check())


@pytest.mark.parametrize("text", ["Okay, sounds good!", "Submit my order."])
def test_checkout_intent_after_the_approval_expired_asks_to_hear_the_total(scenario, text):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        run.clock.now += 60
        await run.relay.handle_timer()

        await run.relay.handle_text(text)
        assert run.messages[-1]["text"] == "Tap to hear the total again, or say cancel."
        assert run.transport.sent == [("Dinner", transport.framing(False))]
        assert run.transport.confirms == []
        await run.relay.handle_client({"type": "tap"})
        assert "$21.39 total" in run.messages[-1]["text"]
        assert run.relay.presentation_id == run.messages[-1]["id"]

    asyncio.run(check())


@pytest.mark.parametrize("new_total", ["21.39", "25.39"])
def test_pending_cart_change_disarms_old_hold_before_sending_and_requires_new_hold(scenario, new_total):
    async def check():
        run = scenario(dry_run=False)
        assert not run.relay.busy
        await run.relay.handle_text("Dinner")
        assert run.relay.busy
        old_id = await run.cart()
        await run.acknowledge(old_id)
        assert run.relay.cart_pending and not run.relay.busy
        old_hold = {"type": "confirm_hold", "id": old_id, "total": "$21.39"}

        send = run.transport.send

        async def record_send(text, framing=None):
            assert run.relay.presentation_id is None
            assert run.relay.busy and not run.relay.cart_pending
            await send(text, framing)

        run.transport.send = record_send
        run.clock.now += 1
        await run.relay.handle_text("Yes, add fries.")
        assert run.transport.sent[-1] == ("Yes, add fries.", None)
        assert run.turns.begun == [100.0, 101.0]
        assert run.relay.busy
        state = run.relay.state_payload()
        assert state["mood"] == "thinking" and state["caption"] == "Updating your order…"
        await run.relay.handle_client(old_hold)
        assert run.transport.confirms == []

        new_id = await run.cart(new_total)
        assert run.relay.cart_pending and not run.relay.busy
        assert new_id != old_id and run.relay.presentation_id == new_id
        assert f"${new_total} total" in run.messages[-1]["text"]
        await run.acknowledge(old_id)
        await run.hold(new_id)
        assert run.transport.confirms == []
        await run.acknowledge(new_id)
        await run.relay.handle_client(old_hold)
        assert run.transport.confirms == []
        await run.hold(new_id)
        assert run.transport.confirms == [Decimal(new_total)]

    asyncio.run(check())


@pytest.mark.parametrize("dry_run", [True, False], ids=["silent-discard", "live-checkout"])
def test_busy_while_discard_or_checkout_is_pending_outside_thinking_mood(scenario, dry_run):
    async def check():
        run = scenario(dry_run=dry_run)
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        await run.hold()
        if dry_run:
            await run.relay.handle_text("A second order")
            assert run.relay.state_payload()["mood"] == "idle"
        else:
            await run.group("error", "Trouble placing the order.")
            assert run.relay.state_payload()["mood"] == "error"
        assert run.relay.busy

    asyncio.run(check())


@pytest.mark.parametrize("reply", [
    "DoorDash shows no active carts, so there was nothing to discard. I didn’t place an order.",
    "I cleared your Demo Roast cart and verified that no active DoorDash carts remain. No order was placed.",
])
def test_a_discard_with_no_cart_left_ends_the_wait(scenario, reply):
    run = scenario(dry_run=False)

    async def check():
        await run.relay.handle_text("Dinner")
        await run.relay.handle_client({"type": "cancel"})
        await run.group("status", "I’ll check for an active cart and empty it without placing an order.")
        assert run.relay.busy  # a promise to look is not the answer
        await run.group("status", reply)  # the summarizer's kind for these: status, not discarded
        assert not run.relay.busy and run.relay.state_payload()["mood"] == "idle"
        await run.relay.handle_text("A new order")
        assert run.transport.sent[-1] == ("A new order", transport.framing(False))

    asyncio.run(check())


@pytest.mark.parametrize("command", ["cancel", "Never mind!", "stop the order", None])
def test_cancel_word_or_client_discards_cart_and_ends_order(scenario, command):
    run = scenario(dry_run=False)

    async def check():
        await run.relay.handle_text("Dinner")
        speak_id = await run.cart()
        await run.acknowledge(speak_id)
        run.clock.now += 2
        if command is None:
            await run.relay.handle_client({"type": "cancel"})
        else:
            await run.relay.handle_text(command)
        discard = "Please discard the cart and remove everything from it. Do not place any order."
        assert run.transport.sent[-1] == (discard, None)
        assert run.turns.begun == [100.0, 102.0]
        assert run.relay.state_payload()["mood"] == "thinking"
        assert run.relay.state_payload()["total"] is None
        count = len(run.messages)
        await run.relay.handle_client({"type": "tap"})
        assert len(run.messages) == count
        await run.acknowledge(speak_id)
        await run.hold()
        assert run.transport.confirms == []
        await run.group("status", "I'll remove it.")
        await run.relay.handle_text("A taco before the discard completes")
        assert len(run.transport.sent) == 2
        assert run.relay.state_payload()["mood"] == "thinking"
        await run.group("discarded", "I discarded the cart.")
        assert run.relay.state_payload()["mood"] == "idle"
        await run.relay.handle_text("A new order")
        assert run.transport.sent[-1] == ("A new order", transport.framing(False))

    asyncio.run(check())


def test_changed_total_invalidates_approval_even_after_dry_run(scenario):
    run = scenario()

    async def check():
        await run.relay.handle_text("Dinner")
        old_id = await run.cart("20.00")
        await run.acknowledge(old_id)
        new_id = await run.cart("21.39")
        await run.acknowledge(old_id)
        await run.hold()
        assert all(record["kind"] != "confirm" for record in run.audit_records())
        await run.acknowledge(new_id)
        await run.hold()

        await run.acknowledge(await run.cart("21.39"))
        await run.hold()
        latest_id = await run.cart("22.50")
        assert run.relay.state_payload()["total"] == "$22.50"
        assert run.relay.state_payload()["mood"] == "confirm"
        await run.hold()
        assert [r["total"] for r in run.audit_records() if r["kind"] == "confirm"] == ["21.39"]
        await run.acknowledge(latest_id)
        await run.hold()
        assert [r["total"] for r in run.audit_records() if r["kind"] == "confirm"] == ["21.39", "22.50"]
        assert run.transport.confirms == []

    asyncio.run(check())


def test_unverified_total_disarms_and_keeps_the_cart_pending(scenario):
    run = scenario(dry_run=False)

    async def check():
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        await run.acknowledge(await run.cart(verified=False))
        assert run.messages[-1]["text"] == "There are burritos in your cart."
        assert run.relay.state_payload()["total"] is None
        await run.relay.handle_client({"type": "tap"})
        await run.acknowledge(run.messages[-1]["id"])
        await run.hold()
        await run.relay.handle_text("yes")
        assert run.transport.confirms == []
        assert len(run.transport.sent) == 1
        record = run.audit_records()[-1]
        assert record["kind"] == "cart" and record["total"] == "21.39" and record["verified_total"] is None

    asyncio.run(check())


@pytest.mark.parametrize(("price_kind", "overlap", "later_amount"), [
    ("cart", False, None),
    ("status", True, None),
    ("cart", False, "$21.39"),
])
def test_price_first_split_cart_arms_after_items_arrive(scenario, price_kind, overlap, later_amount):
    async def check():
        run = scenario(dry_run=False)
        run.cfg.verbatim_short_replies = True
        price = "FINAL TOTAL: $21.39"
        items = "One burrito from Demo Taqueria."
        if later_amount is not None:
            items += f"\nUpdated total {later_amount}."
        summaries = iter([
            Summary("Devin has the total.", price_kind, Decimal("21.39"), "$21.39", [], None),
            Summary("Cart ready.", "cart", Decimal("21.39"), "$21.39", [Item("Burrito", 1)], None),
        ])
        summarizing_price = asyncio.Event()
        release_price = asyncio.Event()

        async def summarize(text):
            if overlap and text == price:
                summarizing_price.set()
                await release_price.wait()
            return next(summaries)

        run.summarizer.summarize = summarize
        await run.relay.handle_text("Dinner")
        assert run.turns.add(transport.Reply("price", price, 100, 100))
        run.clock.now = 101.5
        assert run.turns.ready(run.clock())
        first_group = asyncio.create_task(run.relay.handle_group(*run.turns.take_group()))
        if overlap:
            await summarizing_price.wait()
        else:
            await first_group
            assert run.relay.presentation_id is None

        run.clock.now = 102
        assert run.turns.add(transport.Reply("items", items, 102, 102))
        await run.relay.on_reply()
        release_price.set()
        await first_group
        assert run.relay.presentation_id is None
        run.clock.now = 103.5
        assert run.turns.ready(run.clock())
        await run.relay.handle_group(*run.turns.take_group())
        assert run.relay.state_payload()["items_count"] == 1
        if later_amount is not None:
            assert run.relay.state_payload()["total"] is None
            assert run.relay.presentation_id is None
            return

        assert run.relay.state_payload()["total"] == "$21.39"
        assert run.relay.state_payload()["mood"] == "confirm"
        await run.hold()
        assert run.transport.confirms == []
        await run.acknowledge(run.messages[-1]["id"])
        await run.hold()
        assert run.transport.confirms == [Decimal("21.39")]

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize("revision", ["Updated total $43.99", "Replaced the burritos with tacos."])
def test_timed_out_summary_cannot_rearm_an_old_final_total(scenario, revision):
    async def check():
        run = scenario(dry_run=False)
        run.cfg.verbatim_short_replies = True
        run.relay.turns = TurnBuffer(quiet_seconds=0)
        cart = Summary("Cart ready.", "cart", Decimal("21.39"), "$21.39", [Item("Tacos", 1)], None)
        run.relay.summarizer = SimpleNamespace(
            summarize=AsyncMock(side_effect=[TimeoutError(), cart, cart]),
        )
        inbox = asyncio.Queue()
        speeches = asyncio.Queue()

        async def replies():
            while True:
                yield await inbox.get()

        async def emit(msg):
            await run.emit(msg)
            if msg["type"] == "speak":
                speeches.put_nowait(msg)

        run.relay.emit = emit
        run.transport.replies = replies
        await run.relay.handle_text("Dinner")
        task = asyncio.create_task(run.relay.run_replies())
        try:
            inbox.put_nowait(transport.Reply("cart", "FINAL TOTAL: $21.39", 101, 101))
            await speeches.get()
            assert run.relay.presentation_id is None
            inbox.put_nowait(transport.Reply("revision", revision, 102, 102))
            revised = await speeches.get()
            await run.acknowledge(revised["id"])
            await run.relay.handle_client({"type": "confirm_hold", "id": revised["id"], "total": "$21.39"})
            assert run.transport.confirms == []
            assert run.relay.state_payload()["total"] is None

            inbox.put_nowait(transport.Reply("final", "FINAL TOTAL: $21.39", 103, 103))
            fresh = await speeches.get()
            await run.acknowledge(fresh["id"])
            await run.relay.handle_client({"type": "confirm_hold", "id": fresh["id"], "total": "$21.39"})
            assert run.transport.confirms == [Decimal("21.39")]
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(asyncio.wait_for(check(), timeout=2))


def test_hold_requires_displayed_total_on_cart_revision(scenario):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        displayed_total = run.relay.state_payload()["total"]
        revised_id = await run.cart("22.39", quantity=2**31)
        await run.acknowledge(revised_id)
        for total in (displayed_total, "$022.39", None):
            await run.relay.handle_client({"type": "confirm_hold", "id": revised_id, "total": total})
            assert run.transport.confirms == []

        state = run.relay.state_payload()
        assert state["items_count"] == 99
        await run.relay.handle_client({"type": "confirm_hold", "id": revised_id, "total": state["total"]})
        assert run.transport.confirms == [Decimal("22.39")]

    asyncio.run(check())


def test_negative_item_count_is_clamped_and_cart_is_unverified(scenario):
    run = scenario()

    async def check():
        await run.relay.handle_text("Dinner")
        await run.cart(quantity=-1)
        assert run.relay.state_payload()["items_count"] == 0
        assert run.relay.presentation_id is None

    asyncio.run(check())


@pytest.mark.parametrize("acknowledged", [False, True], ids=["silence", "acknowledgement"])
def test_lost_turn_speaks_error_once_at_deadline(scenario, acknowledged):
    run = scenario()

    async def check():
        await run.relay.handle_text("Dinner")
        if acknowledged:
            run.clock.now += 1
            acknowledgement = "I'll build the cart."
            run.turns.add(transport.Reply("ack", acknowledgement, 101, run.clock.now))
            assert run.turns.take() == acknowledgement
            await run.group("status", acknowledgement)
        run.clock.now = 459
        await run.relay.handle_timer()
        assert run.relay.state_payload()["mood"] == "thinking"
        run.clock.now += 1
        await run.relay.handle_timer()
        assert run.messages[-2]["mood"] == "error"
        assert run.messages[-1]["text"] == "I lost Devin for a moment."
        count = len(run.messages)
        await run.relay.handle_timer()
        assert len(run.messages) == count

    asyncio.run(check())


def test_status_after_answered_question_gets_a_fresh_deadline(scenario):
    async def check():
        run = scenario()
        await run.relay.handle_text("Dinner")

        async def reply(kind, text):
            run.turns.add(transport.Reply(kind, text, run.clock.now, run.clock.now))
            context, latest = run.turns.take_group()
            run.summarizer.summaries.append(Summary(text, kind, None, None, [], None))
            await run.relay.handle_group(context, latest)

        run.clock.now += 5
        await reply("question", "Chicken or beef?")
        run.clock.now += run.turns.deadline_seconds
        assert not run.turns.expired(run.clock.now)
        await reply("status", "Still looking.")
        assert run.relay.busy_elapsed_seconds == 5 + run.turns.deadline_seconds
        assert run.turns.take(whole_turn=True) == "Chicken or beef?\nStill looking."
        run.clock.now += run.turns.deadline_seconds - 1
        await run.relay.handle_timer()
        assert run.relay.state_payload()["mood"] == "thinking"
        run.clock.now += 1
        await run.relay.handle_timer()
        assert run.relay.state_payload()["mood"] == "error"
        assert run.messages[-1]["text"] == "I lost Devin for a moment."

    asyncio.run(check())


@pytest.mark.parametrize("early", [True, False], ids=["result-screen", "already-idle"])
def test_dry_run_queues_next_order_until_discard_completes(scenario, early):
    run = scenario()

    async def check():
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        await run.hold()
        if not early:
            run.clock.now += 10
            await run.relay.handle_timer()
        await run.relay.handle_text("A taco, please")
        assert run.relay.state_payload()["mood"] == "idle"
        assert len(run.transport.sent) == 2
        assert run.transport.sent[-1][0].startswith("Please discard the cart")

        messages = run.messages.copy()
        await run.group("status", "I'll remove it.")
        assert run.messages == messages
        assert len(run.transport.sent) == 2
        await run.group("discarded", "The cart is empty.")
        assert run.transport.sent[-1] == ("A taco, please", transport.framing(True))
        assert run.messages[len(messages):] == [run.relay.state_payload()]
        assert run.relay.state_payload()["mood"] == "thinking"
        assert run.transport.confirms == []

    asyncio.run(check())


def test_failed_discard_post_remains_retryable(scenario, monkeypatch):
    run = scenario()

    async def check():
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        send = AsyncMock(side_effect=[RuntimeError("503"), None])
        monkeypatch.setattr(run.transport, "send", send)

        await run.relay.handle_client({"type": "cancel"})
        assert run.relay.state_payload()["mood"] == "error"
        await run.hold()
        await run.relay.handle_text("A taco before the discard completes")
        assert send.await_count == 1
        assert run.transport.confirms == []

        await run.relay.handle_client({"type": "cancel"})
        assert send.await_count == 2
        assert send.await_args_list[0] == send.await_args_list[1]
        await run.group("discarded", "The cart is empty.")
        assert run.relay.state_payload()["mood"] == "idle"

    asyncio.run(check())


@pytest.mark.parametrize("failed", [False, True], ids=["discard-in-flight", "discard-retry"])
def test_cancel_drops_new_order_queued_behind_dry_run_discard(scenario, monkeypatch, failed):
    run = scenario()

    async def check():
        await run.relay.handle_text("Dinner")
        cart_id = await run.cart()
        await run.acknowledge(cart_id)
        await run.relay.handle_client({"type": "confirm_hold", "id": cart_id, "total": "$21.39"})
        assert run.relay.state_payload()["mood"] == "ordered"
        send = AsyncMock(side_effect=[RuntimeError("503"), None] if failed else None)
        monkeypatch.setattr(run.transport, "send", send)
        await run.relay.handle_text("A taco, please")
        assert send.await_count == 1
        await run.relay.handle_text("Cancel")
        assert send.await_count == (2 if failed else 1)
        await run.group("discarded", "The cart is empty.")
        assert run.relay.state_payload()["mood"] == "idle"
        assert all(call.args[0].startswith("Please discard the cart") for call in send.await_args_list)

    asyncio.run(check())


@pytest.mark.parametrize("dry_run", [True, False])
def test_cancel_dismisses_result_immediately(scenario, dry_run):
    run = scenario(dry_run=dry_run)

    async def check():
        await run.relay.handle_text("Dinner")
        cart_id = await run.cart()
        await run.acknowledge(cart_id)
        await run.relay.handle_client({"type": "confirm_hold", "id": cart_id, "total": "$21.39"})
        if not dry_run:
            await run.group("placed", "Order placed.")
        assert run.relay.state_payload()["mood"] == "ordered"
        await run.relay.handle_client({"type": "cancel"})
        assert run.relay.state_payload()["mood"] == "idle"
        assert run.relay.state_payload()["total"] is None
        if dry_run:
            assert run.transport.sent[-1][0].startswith("Please discard the cart")

    asyncio.run(check())


def test_stalled_summary_allows_timer_and_cancel_and_drops_stale_result(scenario):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        started = asyncio.Event()
        release = asyncio.Event()

        async def summarize(_):
            started.set()
            await release.wait()
            return Summary("Cart ready.", "cart", Decimal("21.39"), "$21.39", [Item("Taco", 1)], None)

        run.relay.summarizer = SimpleNamespace(summarize=summarize)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(run.relay.handle_group("FINAL TOTAL: $21.39"))
            await started.wait()
            run.clock.now += 360
            await run.relay.handle_timer()
            assert run.relay.state_payload()["mood"] == "error"
            await run.relay.handle_client({"type": "cancel"})
            assert run.relay.state_payload()["mood"] == "thinking"
            release.set()
        assert run.relay.presentation_id is None
        assert all(entry["kind"] != "cart" for entry in run.audit_records())

    asyncio.run(asyncio.wait_for(check(), timeout=1))


def test_summary_deadline_stops_stalled_provider(scenario, monkeypatch):
    assert order._SUMMARY_SECONDS == 20
    monkeypatch.setattr(order, "_SUMMARY_SECONDS", 0.01)

    async def check():
        run = scenario()
        await run.relay.handle_text("Dinner")
        cancelled = asyncio.Event()

        async def summarize(_):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        run.relay.summarizer = SimpleNamespace(summarize=summarize)
        await run.relay.handle_group("A reply from Devin.")
        assert cancelled.is_set()
        assert run.messages[-1]["text"] == "I didn't catch Devin's reply."
        assert run.relay.presentation_id is None

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize("recovery_reply", [None, "", " \t\n"])
def test_failed_poll_revokes_the_cart_and_recovery_asks_for_a_tap_instead_of_re_announcing(scenario, recovery_reply):
    async def check():
        run = scenario(dry_run=False)
        run.relay.turns = TurnBuffer(quiet_seconds=0)
        sent = asyncio.Event()
        fail = asyncio.Event()
        retry_started = asyncio.Event()
        recover = asyncio.Event()
        recovered = asyncio.Event()
        posted = []
        polls = 0
        failed_at = 0

        async def list_messages(*args, **kwargs):
            nonlocal polls, failed_at
            polls += 1
            if polls == 1:
                return []
            if polls == 2:
                await sent.wait()
                return [{
                    "event_id": "cart", "source": "devin", "created_at": 101,
                    "message": "FINAL TOTAL: $21.39",
                }]
            if polls == 3:
                await fail.wait()
                failed_at = time.monotonic()
                raise TimeoutError("poll timed out")
            if polls == 4:
                assert time.monotonic() - failed_at >= 0.2
                retry_started.set()
                await recover.wait()
                if recovery_reply is None:
                    return []
                return [{
                    "event_id": "blank", "source": "devin", "created_at": 102,
                    "message": recovery_reply,
                }]
            recovered.set()
            await asyncio.Future()

        async def send_message(_session_id, text):
            posted.append(text)
            sent.set()

        presentation = asyncio.Event()

        async def emit(msg):
            await run.emit(msg)
            if msg["type"] == "speak" and run.relay.presentation_id == msg["id"]:
                presentation.set()

        run.relay.emit = emit
        fake_client = SimpleNamespace(list_messages=list_messages, send_message=send_message)
        run.relay.transport = transport.V3SessionTransport(
            fake_client, "session", poll_seconds=0, log_path=run.cfg.orders_log,
        )
        run.summarizer.summaries.append(Summary(
            "Cart ready.", "cart", Decimal("21.39"), "$21.39", [Item("Taco", 1)], None,
        ))
        app = create_app(run.relay, "test-secret")
        async with app.router.lifespan_context(app):
            await run.relay.handle_text("Dinner")
            await presentation.wait()
            old_id = run.relay.presentation_id
            await run.acknowledge(old_id)
            fail.set()
            await retry_started.wait()
            # A failed poll revokes the armed cart.
            assert run.relay.presentation_id is None
            await run.hold(old_id)
            assert len(posted) == 1

            recover.set()
            await recovered.wait()
            await run.relay.handle_timer()
            # The cart was already heard: no re-announcement, the screen asks for a tap instead.
            state = run.relay.state_payload()
            assert (state["mood"], state["caption"]) == ("idle", "Tap to hear the total again")
            assert run.relay.presentation_id is None
            await run.hold(old_id)
            assert len(posted) == 1
            await run.relay.handle_client({"type": "tap"})
            fresh_id = run.relay.presentation_id
            assert fresh_id is not None and fresh_id != old_id
            await run.acknowledge(fresh_id)
            await run.hold(fresh_id)
            assert posted[-1] == "CONFIRM ORDER $21.39"

    asyncio.run(asyncio.wait_for(check(), timeout=3))


def test_lost_live_checkout_reply_keeps_order_locked_until_devin_replies(scenario):
    run = scenario(dry_run=False)

    async def check():
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        await run.hold()
        run.clock.now += 360
        await run.relay.handle_timer()
        assert run.relay.state_payload()["mood"] == "error"
        assert run.messages[-1]["text"] == "I lost Devin for a moment."
        await run.hold()
        await run.relay.handle_text("Start another order")
        assert len(run.transport.sent) == 1
        assert run.transport.confirms == [Decimal("21.39")]
        await run.group("placed", "The order is placed.")
        assert run.relay.state_payload()["mood"] == "ordered"

    asyncio.run(check())


def test_eta_received_during_placement_summary_preserves_ordered_result(scenario):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        cart_id = await run.cart()
        await run.acknowledge(cart_id)
        await run.relay.handle_client({"type": "confirm_hold", "id": cart_id, "total": "$21.39"})
        summarizing = asyncio.Event()
        release = asyncio.Event()

        async def summarize(_):
            summarizing.set()
            await release.wait()
            return Summary("Order placed.", "placed", None, None, [], "40 min")

        run.relay.summarizer = SimpleNamespace(summarize=summarize)
        task = asyncio.create_task(run.relay.handle_group("Order placed."))
        await summarizing.wait()
        await run.relay.on_reply()  # The reply pump buffers the next group during summarization.
        release.set()
        await task
        assert run.relay.state_payload()["mood"] == "ordered"

        run.relay.summarizer = run.summarizer
        run.clock.now += 9
        await run.group("status", "The driver should arrive sooner.", eta="25 min")
        result = run.relay.state_payload()
        assert (result["mood"], result["caption"], result["eta"]) == ("ordered", "Ordered", "25 min")
        run.clock.now += 1
        await run.relay.handle_timer()
        assert run.relay.state_payload()["mood"] == "idle"

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize("action", ["hold", "repeat"])
def test_buffered_new_reply_invalidates_previous_approval(scenario, action):
    async def check():
        run = scenario(dry_run=False)
        turns = run.relay.turns = TurnBuffer()
        await run.relay.handle_text("Dinner")
        original_id = await run.cart()
        await run.acknowledge(original_id)
        received = asyncio.Event()

        async def replies():
            yield transport.Reply("updated", "FINAL TOTAL: $42.39", 101, 101)
            received.set()

        task = asyncio.create_task(
            pump(replies(), turns, run.relay.handle_group, clock=run.clock, on_reply=run.relay.on_reply)
        )
        try:
            await received.wait()
            assert not turns.ready(run.clock())
            if action == "repeat":
                await run.relay.handle_client({"type": "tap"})
                await run.acknowledge(run.messages[-1]["id"])
                await run.hold()
            else:
                await run.hold(original_id)
            assert run.transport.confirms == []
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(asyncio.wait_for(check(), timeout=1))


def test_server_reply_during_presentation_cannot_rearm_stale_cart(scenario):
    async def check():
        run = scenario(dry_run=False)
        run.relay.turns = TurnBuffer()
        presenting = asyncio.Event()
        received = asyncio.Event()

        async def emit(msg):
            await run.emit(msg)
            if msg.get("mood") == "confirm":
                presenting.set()
                await received.wait()

        async def replies():
            await presenting.wait()
            yield transport.Reply("updated", "FINAL TOTAL: $42.39", 101, 101)
            received.set()

        run.relay.emit = emit
        run.transport.replies = replies
        app = create_app(run.relay, "test-secret")
        async with app.router.lifespan_context(app):
            await run.relay.handle_text("Dinner")
            presentation_id = await run.cart()
            await run.acknowledge(presentation_id)
            await run.hold(presentation_id)
            assert run.transport.confirms == []

    asyncio.run(asyncio.wait_for(check(), timeout=1))


def test_hold_requires_current_presentation_id(scenario):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        old_id = await run.cart()
        await run.acknowledge(old_id)
        current_id = await run.cart("23.39")
        await run.acknowledge(current_id)

        await run.hold(old_id)
        assert run.transport.confirms == []
        await run.relay.handle_client({"type": "confirm_hold"})
        assert run.transport.confirms == []
        await run.hold(current_id)
        assert run.transport.confirms == [Decimal("23.39")]

    asyncio.run(check())


@pytest.fixture
def malformed_summarizer():
    completions = SimpleNamespace(create=AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="{invalid json"))],
    )))
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return llm.OpenAISummarizer("fake-key", "test-model", client=client)


def test_malformed_summary_keeps_checkout_locked(scenario, malformed_summarizer):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        await run.hold()

        run.relay.summarizer = malformed_summarizer
        await run.relay.handle_group("I'm checking out.")
        await run.relay.handle_text("Another order")
        assert len(run.transport.sent) == 1
        assert run.messages[-1]["text"] == "Devin's still working on it."
        run.relay.summarizer = run.summarizer

        await run.group("placed", "Your order was placed.")
        run.clock.now += 10
        await run.relay.handle_timer()
        await run.relay.handle_text("Another order")
        assert len(run.transport.sent) == 2

    asyncio.run(check())


def test_malformed_summary_outside_checkout_returns_to_idle(scenario, malformed_summarizer):
    async def check():
        run = scenario()
        await run.relay.handle_text("Dinner")
        assert run.relay.state_payload()["mood"] == "thinking"
        run.relay.summarizer = malformed_summarizer
        await run.relay.handle_group("Chicken or veggie?")
        assert run.relay.state_payload()["mood"] == "idle"
        assert run.messages[-1]["text"] == "I didn't catch Devin's reply."

        await run.relay.handle_text("Chicken, please.")
        assert run.transport.sent[-1] == ("Chicken, please.", None)

    asyncio.run(check())


@pytest.mark.parametrize("cancel", [False, True], ids=["checkout", "discard"])
def test_live_error_keeps_checkout_locked_until_placed(scenario, cancel):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        await run.hold()
        assert run.transport.confirms == [Decimal("21.39")]
        if cancel:
            await run.relay.handle_client({"type": "cancel"})

        await run.group("error", "I couldn't discard the cart." if cancel else "Checkout failed.")
        state, speech = run.messages[-2:]
        sent_count = len(run.transport.sent)
        await run.relay.handle_text("Another order")
        assert len(run.transport.sent) == sent_count
        assert state["mood"] == "error"
        assert speech["text"] == "Devin reported a problem. Check the order in the Devin app."

        await run.acknowledge(await run.cart("22.39"))
        await run.hold()
        assert run.transport.confirms == [Decimal("21.39")]

        await run.group("placed", "Your order was placed.")
        run.clock.now += 10
        await run.relay.handle_timer()
        await run.relay.handle_text("Another order")
        assert run.transport.sent[-1] == ("Another order", transport.framing(False))

    asyncio.run(check())


def test_cancel_acknowledgement_keeps_checkout_locked(scenario):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        await run.hold()
        await run.relay.handle_client({"type": "cancel"})

        await run.group("status", "I'll remove the item and clear the cart.")
        await run.relay.handle_text("Another order")
        assert len(run.transport.sent) == 2

        await run.group("placed", "Your order was placed.")
        assert run.relay.state_payload()["mood"] == "ordered"
        run.clock.now += 10
        await run.relay.handle_timer()
        await run.relay.handle_text("Another order")
        assert len(run.transport.sent) == 3

    asyncio.run(check())


def test_cancel_keeps_already_buffered_checkout_outcome(scenario):
    async def check():
        run = scenario(dry_run=False)
        turns = run.relay.turns = TurnBuffer()
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart())
        await run.hold()
        outcome = "Your order was placed."
        turns.add(transport.Reply("outcome", outcome, 101, 101))
        run.clock.now = 102

        await run.relay.handle_client({"type": "cancel"})
        assert turns.take() == outcome

    asyncio.run(check())


def test_price_only_cart_never_arms_even_on_repeat(scenario):
    async def check():
        run = scenario(dry_run=False)
        await run.relay.handle_text("Dinner")
        await run.acknowledge(await run.cart(quantity=None))
        await run.hold()
        await run.relay.handle_client({"type": "tap"})
        await run.acknowledge(run.messages[-1]["id"])
        await run.hold()
        assert run.transport.confirms == []
        assert all(msg.get("mood") != "confirm" for msg in run.messages)

    asyncio.run(check())


@pytest.mark.parametrize("confirm", [False, True], ids=["send", "send-confirm"])
def test_reply_received_during_post_is_kept(scenario, confirm):
    async def check():
        run = scenario(dry_run=False)
        turns = run.relay.turns = TurnBuffer()
        if confirm:
            await run.relay.handle_text("Dinner")
            await run.acknowledge(await run.cart())
            handler = run.hold
        else:
            async def handler():
                await run.relay.handle_text("Dinner")

        post_started = asyncio.Event()
        received = asyncio.Event()

        async def post(*args, **kwargs):
            post_started.set()
            await received.wait()

        async def replies():
            await post_started.wait()
            yield transport.Reply("fast", "A reply during the POST.", 100, 100)
            received.set()

        if confirm:
            run.transport.send_confirm = post
        else:
            run.transport.send = post
        task = asyncio.create_task(pump(replies(), turns, AsyncMock(), clock=run.clock))
        try:
            await handler()
            assert turns.take() == "A reply during the POST."
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize("text,expected", [
    ("Build the cart. Do not place the order.", False),
    ("Don't place it yet, add fries", False),
    ("never check out without asking", False),
    ("Add fries and then place it", True),
    ("Confirm my order", True),
    ("I want to order a pizza", False),
    ("order from Demo Roast", False),
])
def test_explicit_checkout_phrase_ignores_negations_and_food_requests(text, expected):
    assert order.explicit_checkout_phrase(text) is expected


def test_child_progress_emits_clean_captions_without_touching_cart_or_speech(scenario):
    async def check():
        run = scenario(dry_run=False)
        exhausted = asyncio.Event()

        async def progress():
            for text in (
                "It came to twelve fifty.", "We sent it to the kitchen.",
                "Your cart is ready.\nFINAL TOTAL: $30.00", "Your order went through.",
                "Searching the neighborhood. It came to twelve fifty.",
                "I found a burrito at Demo Burrito Bar. We sent it to the kitchen.",
                "Found dinner at Demo Burrito Bar.", "Found a restaurant!",
                "Added one burrito to your cart.\nGetting the total. FINAL TOTAL: $21.39",
            ):
                yield text
            exhausted.set()

        run.transport.progress = progress
        listener = run.relay.progress_listener = AsyncMock()
        await run.relay.handle_text("Dinner")
        await exhausted.wait()
        captions = [msg["caption"] for msg in run.messages[1:]]
        assert captions == [
            "Looking for restaurants…", "Found Demo Burrito Bar.", "Found a restaurant.",
            "Adding your items…", "Getting the total…",
        ]
        assert run.relay.progress_caption == "Getting the total…"
        assert [call.args[0] for call in listener.await_args_list] == captions
        assert all(msg["type"] == "state" and msg["mood"] == "thinking" for msg in run.messages)
        assert all(msg["total"] is None and not msg["items"] for msg in run.messages)
        assert not run.relay.cart_pending and run.relay.presentation_id is None
        await run.relay.handle_client({"type": "confirm_hold", "id": 1, "total": "$21.39"})
        assert run.transport.confirms == []
        assert [record["kind"] for record in run.audit_records()] == ["sent"]

        await run.acknowledge(await run.cart())
        await run.hold()
        assert run.transport.confirms == [Decimal("21.39")]

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize(("location", "caption"), [
    ("from Demo Taqueria", "Found Demo Taqueria."),
    ("at St. Mary's Bar & Grill", "Found St. Mary's Bar & Grill."),
    ("from Café Élan. It came to twelve fifty.", "Found Café Élan."),
    ("at Wing-Stop 24, checking now.", "Found Wing-Stop 24."),
    ("at " + "A" * 40, "Found " + "A" * 40 + "."),
    ("at " + "A" * 41, "Found a restaurant."),
    ("at A", "Found a restaurant."),
    ("from twelve fifty", "Found a restaurant."),
    ("at Store/ignore", "Found a restaurant."),
    ("at an unlisted restaurant", "Found a restaurant."),
])
def test_found_stage_only_includes_a_bounded_restaurant_name(location, caption):
    assert order._progress_caption(f"Found a match {location}") == caption


@pytest.mark.parametrize("end", ["cart", "discard", "timeout", "shutdown"])
def test_child_poll_stops_with_the_order_turn(scenario, end):
    async def check():
        run = scenario()
        started, stopped = asyncio.Event(), asyncio.Event()

        async def progress():
            yield "Looking for burritos."
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async def replies():
            await asyncio.Event().wait()
            yield

        run.transport.progress = progress
        run.transport.replies = replies
        reader = asyncio.create_task(run.relay.run_replies())
        try:
            await run.relay.handle_text("Dinner")
            await started.wait()
            assert run.relay.state_payload()["caption"] == "Looking for restaurants…"
            if end == "question":
                await run.group("question", "Chicken or beef?")
            elif end == "cart":
                await run.cart()
            elif end == "discard":
                await run.relay.handle_text("cancel")
                assert run.relay.state_payload()["caption"] == "Discarding the cart…"
            elif end == "timeout":
                run.clock.now += run.turns.deadline_seconds
                await run.relay.handle_timer()
            else:
                reader.cancel()
            await stopped.wait()
        finally:
            reader.cancel()
            with suppress(asyncio.CancelledError):
                await reader

    asyncio.run(asyncio.wait_for(check(), timeout=1))


@pytest.mark.parametrize("text,expected", [
    ("Cancel.", True), ("cancel the order", True), ("Please cancel it!", True), ("Stop", False),
    ("stop it", False), ("stop that", False), ("stop the order", True),
    ("cancel this order", True), ("cancel my order", True), ("could you cancel my order", True),
    ("can you cancel it", True), ("please cancel the cart", True),
    ("Never mind.", True), ("nevermind", True), ("cancel my lunch and get pizza", False),
    ("Can you stop by the store", False), ("取消", False),
])
def test_is_cancel_accepts_short_cancel_commands_only(text, expected):
    assert order.is_cancel(text) is expected


def test_direct_stop_during_cart_keeps_the_order_and_sends_nothing(scenario):
    async def check():
        run = scenario()
        await run.relay.handle_text("Dinner")
        cart = await run.cart()
        for words in ("stop", "Stop that!", "stop it"):
            await run.relay.handle_text(words)
        assert run.relay.presentation_id == cart
        assert run.relay.cart_pending
        assert len(run.transport.sent) == 1

    asyncio.run(check())


def test_progress_keeps_running_through_a_question_without_covering_it(scenario):
    async def check():
        run = scenario()
        lines = asyncio.Queue()

        async def progress():
            while True:
                yield await lines.get()

        run.transport.progress = progress
        await run.relay.handle_text("Dinner")
        await run.group("question", "Chicken or beef?")
        await lines.put("Found a match at Demo Burrito Bar.")
        await asyncio.sleep(0.05)
        assert run.relay.state_payload()["caption"] == "Chicken or beef?"
        await run.group("status", "I'll keep going.")
        await lines.put("Adding the burrito now.")
        await asyncio.sleep(0.05)
        assert run.relay.state_payload()["caption"] == "Adding your items…"

    asyncio.run(check())


def test_an_acknowledgement_without_a_question_mark_is_never_a_question(scenario):
    async def check():
        run = scenario()
        await run.relay.handle_text("Dinner")
        await run.group("question", "I'll check the price for your burrito.")
        assert run.relay.state_payload()["mood"] == "thinking"

    asyncio.run(check())


@pytest.mark.parametrize("line,caption", [
    ("I’ll check squash burrito availability and get the delivery estimate and total with tip.", "Looking for restaurants…"),
    ("Demo Burrito Bar has a Grilled Squash Burrito available.", "Found Demo Burrito Bar."),
    ("It came to twelve fifty.", ""),
    ("We sent it to the kitchen.", ""),
])
def test_real_working_session_lines_map_to_fixed_stage_captions(line, caption):
    assert order._progress_caption(line) == caption
