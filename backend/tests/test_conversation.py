import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent import AskDevin, FrontAgent, Say
from conversation import Conversation
from tests.test_agent import FakeClient, FakeStream, chunk
from tests.test_order import Scenario


class FakeAgent:
    def __init__(self):
        self.events = []
        self.statuses = []
        self.notes = []

    async def turn(self, words, doordash):
        self.statuses.append(doordash)
        for event in self.events:
            yield event

    def note_doordash(self, text):
        self.notes.append(text)


class FakeSpeech:
    def __init__(self):
        self.spoken = []
        self.cancel_all = AsyncMock()

    async def say(self, text, *, source, alert=False, speak_id=None):
        self.spoken.append((source, text, speak_id, alert))
        return speak_id


@pytest.fixture
def voice():
    state = dict(mood="idle", store=None, items=[], eta=None, total=None, caption="")
    relay = SimpleNamespace(
        state_payload=lambda: state, presentation_id=None, busy=False, cart_pending=False,
        progress_caption="", busy_elapsed_seconds=0, handle_text=AsyncMock(), handle_client=AsyncMock(),
    )
    agent, speech = FakeAgent(), FakeSpeech()
    now = [0.0]
    return SimpleNamespace(
        conversation=Conversation(agent, relay, speech, clock=lambda: now[0]), state=state, relay=relay,
        agent=agent, speech=speech, now=now,
    )


def speak(speak_id, text):
    return {"type": "speak", "id": speak_id, "text": text, "audio_url": None}


async def progress(voice, text):
    voice.state.update(mood="thinking", caption=text)
    voice.relay.busy = True
    voice.relay.progress_caption = text
    await voice.relay.progress_listener(text)


def test_progress_speaks_immediately_then_at_most_every_fifteen_seconds(voice):
    async def check():
        await progress(voice, "Looking for restaurants…")
        await voice.conversation.on_speech_finished(1_000_000)
        voice.now[0] = 14.99
        await progress(voice, "Found Demo Burrito Bar.")
        await voice.conversation.on_user_text("Any update?")
        await voice.conversation.on_speech_finished(1_000_001)
        voice.now[0] = 15
        await progress(voice, "Adding your items…")
        assert voice.speech.spoken == [
            ("agent", "Looking for restaurants…", 1_000_000, False),
            ("agent", "Still on it: Found Demo Burrito Bar. 0 seconds so far.", 1_000_001, False),
            ("agent", "Adding your items…", 1_000_002, False),
        ]
        assert voice.agent.notes == [
            "Looking for restaurants…", "Found Demo Burrito Bar.", "Adding your items…",
        ]

    asyncio.run(check())


def test_progress_during_hold_agent_queue_and_relay_playback_is_remembered_only(voice):
    async def check():
        await voice.conversation.on_ptt(True)
        await progress(voice, "Looking for restaurants…")
        await voice.conversation.on_ptt(False)
        assert voice.speech.spoken == []

        voice.agent.events = [Say("Hello there! Good morning.")]
        await voice.conversation.on_user_text("Hello")
        await progress(voice, "Found a restaurant.")
        await voice.conversation.on_speech_finished(1_000_000)
        await voice.conversation.on_relay_speak(speak(5, "Still working."))
        await progress(voice, "Adding your items…")
        await voice.conversation.on_speech_finished(1_000_001)
        await progress(voice, "Getting the total…")
        assert [text for _, text, _, _ in voice.speech.spoken] == [
            "Hello there!", "Good morning.", "Still working.",
        ]
        assert voice.agent.notes == [
            "Looking for restaurants…", "Found a restaurant.", "Still working.",
            "Adding your items…", "Getting the total…",
        ]
        await voice.conversation.on_speech_finished(5)
        await progress(voice, "Getting the total…")
        assert voice.speech.spoken[-1] == ("agent", "Getting the total…", 1_000_002, False)

    asyncio.run(check())


@pytest.mark.parametrize("question", [
    "Any  update?", "How’s it going?", "What’s happening?", "Is it ready?", "How long?", "Status.",
])
def test_busy_status_questions_answer_locally_even_without_child_progress(voice, question):
    async def check():
        voice.relay.busy = True
        voice.relay.busy_elapsed_seconds = 1
        await voice.conversation.on_user_text(question)
        voice.relay.progress_caption = "Found Demo Burrito Bar."
        voice.relay.busy_elapsed_seconds = 85
        await voice.conversation.on_user_text(question)
        voice.relay.busy_elapsed_seconds = 120
        await voice.conversation.on_user_text(question)
        assert [text for _, text, _, _ in voice.speech.spoken] == [
            "Still on it: checking DoorDash. 1 second so far.",
            "Still on it: Found Demo Burrito Bar. 1 minute so far.",
            "Still on it: Found Demo Burrito Bar. 2 minutes so far.",
        ]
        assert voice.agent.statuses == []
        voice.relay.handle_text.assert_not_awaited()
        voice.relay.handle_client.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("end,reported_finished", [
    ("cart", False), ("cart", True), ("cancel", False), ("error", False),
])
def test_end_of_order_progress_revokes_output_before_cart_or_error(voice, tmp_path, end, reported_finished):
    async def check():
        run = Scenario(tmp_path / "orders.jsonl", dry_run=True)
        conversation = Conversation(voice.agent, run.relay, voice.speech, clock=run.clock)
        read = asyncio.Event()

        async def child():
            yield "It came to twelve fifty.\nFound the burritos at Demo Burrito Bar. We sent it to the kitchen."
            read.set()

        async def emit(msg):
            await run.emit(msg)
            if msg["type"] == "speak":
                # Revocation must go through the output before presenting the cart.
                voice.speech.cancel_all.assert_awaited_once()
                await conversation.on_relay_speak(msg)

        run.transport.progress = child
        run.relay.emit = emit
        await run.relay.handle_text("Find a burrito")
        await read.wait()
        assert voice.agent.notes == ["Found Demo Burrito Bar."]
        assert voice.speech.spoken == [("agent", "Found Demo Burrito Bar.", 1_000_000, False)]
        run.clock.now += 23
        await conversation.on_user_text("Any update?")
        assert voice.speech.spoken[-1][1] == "Still on it: Found Demo Burrito Bar. 23 seconds so far."
        if reported_finished:
            # Delivery to another client may still be queued after this callback.
            for _, _, speak_id, _ in voice.speech.spoken:
                await conversation.on_speech_finished(speak_id)
        if end == "cart":
            await run.cart()
            assert voice.speech.spoken[-1][3]  # Cart alert, submitted without a progress acknowledgment.
        elif end == "cancel":
            await run.relay.handle_client({"type": "cancel"})
        else:
            await run.group("error", "Could not find that restaurant.")
            assert voice.speech.spoken[-1][1] == "Could not find that restaurant."
        voice.speech.cancel_all.assert_awaited_once()
        assert run.relay.progress_caption == ""
        assert voice.agent.statuses == []

    asyncio.run(asyncio.wait_for(check(), timeout=2))


def test_status_answers_waiting_behind_regular_speech_cannot_interrupt_it(voice):
    async def check():
        await voice.conversation.on_relay_speak(speak(5, "Still working."))
        voice.relay.busy = True
        await voice.conversation.on_user_text("status")
        await voice.conversation.on_user_text("how long")
        assert len(voice.speech.spoken) == 1
        await voice.conversation.on_speech_finished(5)
        assert [text for _, text, _, _ in voice.speech.spoken[1:]] == [
            "Still on it: checking DoorDash. 0 seconds so far.",
            "Still on it: checking DoorDash. 0 seconds so far.",
        ]
        voice.speech.cancel_all.assert_not_awaited()

    asyncio.run(check())


def test_progress_while_waiting_for_first_agent_clause_only_updates_context(voice):
    async def check():
        started, release = asyncio.Event(), asyncio.Event()

        async def turn(words, status):
            started.set()
            await release.wait()
            yield Say("Hello!")

        voice.agent.turn = turn
        task = asyncio.create_task(voice.conversation.on_user_text("Hello"))
        await started.wait()
        try:
            await progress(voice, "Found a restaurant.")
            assert voice.agent.notes == ["Found a restaurant."]
            assert voice.speech.spoken == []
        finally:
            release.set()
            await task

    asyncio.run(asyncio.wait_for(check(), timeout=2))


def test_model_receives_item_progress_and_redacted_bot_note_together(voice):
    async def check():
        client = FakeClient(chunk(name="ask_devindash"))
        voice.conversation.agent = FrontAgent(client, "test-model")
        await voice.conversation.on_ptt(True)
        await voice.conversation.on_relay_speak(speak(8, "Checking the menu. It costs $10."))
        await progress(voice, "Adding your items…")
        await voice.conversation.on_ptt(False)
        await voice.conversation.on_speech_finished(8)
        await voice.conversation.on_user_text("Can you hear me?")

        status = client.requests[0]["messages"][-2]["content"]
        assert status.endswith(" | progress=Adding your items… | last=Checking the menu.]")
        assert any(message["content"] == "[DoorDash said: Adding your items…]"
                   for message in client.requests[0]["messages"])

    asyncio.run(check())


def test_chitchat_starts_speech_while_agent_is_still_streaming(voice):
    async def check():
        paused, resume = asyncio.Event(), asyncio.Event()

        async def stream(words, status):
            yield Say("Loud ")
            yield Say("and clear! I'm ")
            paused.set()
            await resume.wait()
            yield Say("here.")

        voice.agent.turn = stream
        task = asyncio.create_task(voice.conversation.on_user_text("Can you hear me?"))
        await paused.wait()
        assert voice.speech.spoken == [("agent", "Loud and clear!", 1_000_000, False)]
        resume.set()
        await task
        assert voice.speech.spoken[1:] == [("agent", "I'm here.", 1_000_001, False)]
        voice.relay.handle_text.assert_not_awaited()

    asyncio.run(asyncio.wait_for(check(), timeout=2))


@pytest.mark.parametrize("words,cart_pending,ack", [
    ("A  BURRITO, please!", False, "Got it, let me check with DoorDash."),
    ("Sure, add fries.", True, "Got it, I'll update your order with DoorDash."),
    ("Okay.", False, "Got it, let me check with DoorDash."),
])
def test_requests_reach_relay_verbatim_before_acknowledgement(voice, words, cart_pending, ack):
    forwarded = []
    voice.relay.cart_pending = cart_pending
    voice.relay.handle_text.side_effect = lambda text: forwarded.append((text, voice.speech.spoken.copy()))
    voice.agent.events = [AskDevin(words)]
    asyncio.run(voice.conversation.on_user_text(words))
    expected = [("agent", ack, 1_000_000, False)]
    assert forwarded == [(words, [])]
    assert voice.speech.spoken == expected


def test_hold_during_change_acknowledgement_cannot_check_out_the_old_cart(voice, tmp_path):
    async def check():
        run = Scenario(tmp_path / "orders.jsonl", dry_run=False)
        cart_id = await run.cart()
        await run.acknowledge(cart_id)
        hold = {"type": "confirm_hold", "id": cart_id, "total": run.relay.displayed_total}
        started, resume = asyncio.Event(), asyncio.Event()

        async def say(text, **kwargs):
            started.set()
            await resume.wait()

        voice.speech.say = AsyncMock(side_effect=say)
        conversation = Conversation(voice.agent, run.relay, voice.speech)
        words = "Add extra fries."
        voice.agent.events = [AskDevin(words)]
        task = asyncio.create_task(conversation.on_user_text(words))
        await started.wait()
        try:
            await run.relay.handle_client(hold)
            assert run.transport.confirms == []
            assert run.relay.presentation_id is None
        finally:
            resume.set()
            await task
        voice.speech.say.assert_awaited_once_with(
            "Got it, I'll update your order with DoorDash.", source="agent", speak_id=1_000_000,
        )
        assert [sent for sent, _ in run.transport.sent] == [words]

    asyncio.run(asyncio.wait_for(check(), timeout=2))


@pytest.mark.parametrize("words,cart_pending,busy", [
    (" Cancel! ", True, False), ("Never    mind.", False, True), ("Stop the order.", False, False),
    ("cancel the order", True, False), ("cancel this order", True, False),
    ("cancel my order", False, True), ("Could you cancel my order?", True, False),
    ("Can you cancel it?", False, True), ("Please cancel the cart.", True, False),
])
def test_cancel_bypasses_the_front_agent(voice, words, cart_pending, busy):
    voice.relay.cart_pending = cart_pending
    voice.relay.busy = busy
    asyncio.run(voice.conversation.on_user_text(words))
    assert voice.agent.statuses == []
    assert voice.speech.spoken == []
    voice.relay.handle_text.assert_awaited_once_with(words)


@pytest.mark.parametrize("words", [" STOP? ", "Stop it!", "stop  that"])
def test_stop_interrupts_speech_and_acknowledges_without_touching_cart(voice, words):
    voice.relay.cart_pending = True
    asyncio.run(voice.conversation.on_user_text(words))
    assert voice.speech.spoken == [("agent", "Okay.", 1_000_000, False)]
    voice.speech.cancel_all.assert_awaited_once()
    assert voice.agent.statuses == []
    voice.relay.handle_text.assert_not_awaited()


@pytest.mark.parametrize("words,cart_pending,busy", [
    ("Okay, go ahead!", True, False),
    ("add fries and then place it", True, False),
    ("check out", False, False),
    ("buy it now", False, True),
])
def test_checkout_routes_to_relay_without_acknowledgement(voice, words, cart_pending, busy):
    voice.relay.busy = busy
    voice.relay.cart_pending = cart_pending
    voice.agent.events = [AskDevin(words)]
    asyncio.run(voice.conversation.on_user_text(words))
    assert voice.speech.spoken == []
    voice.relay.handle_text.assert_awaited_once_with(words)


def test_busy_relay_reports_status_without_forwarding(voice):
    words = "Make it two."
    voice.relay.busy = True
    voice.agent.events = [AskDevin(words)]
    asyncio.run(voice.conversation.on_user_text(words))
    assert voice.speech.spoken == [(
        "agent", "DoorDash is still working on your last request. I'll let you know when it's ready.",
        1_000_000, False,
    )]
    voice.relay.handle_text.assert_not_awaited()


def test_tool_discards_only_the_buffered_phrase_before_acknowledgement(voice):
    words = "Any vegetarian options?"
    voice.agent.events = [Say("I hear you! One "), Say("moment"), AskDevin(words), Say("After the tool!")]
    asyncio.run(voice.conversation.on_user_text(words))
    assert [text for _, text, _, _ in voice.speech.spoken] == [
        "I hear you!", "Got it, let me check with DoorDash.",
    ]
    voice.relay.handle_text.assert_awaited_once_with(words)


@pytest.mark.parametrize("deltas", [
    ["That's $", "12 to", "tal!"],
    ["It's 12.", "50 today!"],
    ["It's .", "99 today!"],
    ["That would come to just about 1,", "234.", "50 today!"],
    ["It'll be twen", "ty for that sandwich."],
    ["I just bou", "ght your lunch."],
])
def test_money_clause_is_replaced_and_routed_once(voice, deltas):
    words = "How much is it?"
    voice.agent.events = [*(Say(text) for text in deltas), AskDevin(words)]
    speech_at_handoff = []
    voice.relay.handle_text.side_effect = lambda text: speech_at_handoff.extend(voice.speech.spoken)
    asyncio.run(voice.conversation.on_user_text(words))
    assert speech_at_handoff == []
    assert voice.speech.spoken == [("agent", "Let me check with DoorDash.", 1_000_000, False)]
    voice.relay.handle_text.assert_awaited_once_with(words)


def test_only_latest_held_relay_message_plays_on_release(voice):
    async def check():
        await voice.conversation.on_ptt(True)
        voice.speech.cancel_all.assert_awaited_once()
        await voice.conversation.on_relay_speak(speak(7, "I'm looking."))
        await voice.conversation.on_relay_speak(speak(8, "Chicken or beef?"))
        assert not voice.speech.spoken
        await voice.conversation.on_ptt(False)
        assert voice.speech.spoken == [("relay", "Chicken or beef?", 8, False)]
        assert voice.agent.notes == ["I'm looking.", "Chicken or beef?"]

    asyncio.run(check())


def test_latest_cart_waits_for_every_agent_speech_id(voice):
    async def check():
        voice.agent.events = [Say("Hi there! Nice to meet you.")]
        await voice.conversation.on_user_text("Hello!")
        await voice.conversation.on_relay_speak(speak(7, "I'm looking."))
        voice.relay.presentation_id = 8
        voice.state["mood"] = "confirm"
        await voice.conversation.on_relay_speak(speak(8, "$12 total. Hold the button to order."))
        for finished in (42, 1_000_001, 1_000_001):
            await voice.conversation.on_speech_finished(finished)
            assert len(voice.speech.spoken) == 2
        await voice.conversation.on_speech_finished(1_000_000)
        await voice.conversation.on_speech_finished(1_000_000)
        assert voice.speech.spoken[2:] == [("relay", "$12 total. Hold the button to order.", 8, True)]
        await voice.conversation.on_ptt(True)
        await voice.conversation.on_speech_finished(8)  # The sink reports cancellation.
        await voice.conversation.on_ptt(False)
        voice.speech.cancel_all.assert_awaited_once()
        voice.relay.handle_client.assert_not_awaited()
        assert len(voice.speech.spoken) == 3

    asyncio.run(check())


def test_ordered_alert_and_single_line_money_free_context(voice):
    async def check():
        voice.state.update(mood="ordered", store="Demo Burgers", items=["2× Mini Fries"],
                           eta="25 min", total="$18.99")
        line = ("Your fries are coming.\nThat was $18.99, including 25 cents tip. "
                "It comes to twenty-five. I bought your lunch. Pickup code 734. Enjoy!")
        await voice.conversation.on_relay_speak(speak(9, line))
        assert voice.speech.spoken == [("relay", line, 9, True)]
        await voice.conversation.on_speech_finished(9)
        await voice.conversation.on_user_text("Hello")
        status, = voice.agent.statuses
        assert len(status.splitlines()) == 1
        assert status == ("mood=ordered | store=Demo Burgers | items=2× Mini Fries | "
                          "ETA=25 min | last=Your fries are coming. Enjoy!")
        assert len(voice.agent.notes) == 1

    asyncio.run(check())


@pytest.mark.parametrize("late_reply", [False, True])
def test_barge_in_cancels_a_blocked_model_request(voice, late_reply):
    async def check():
        paused, cancelled, released = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def stream(words, status):
            yield Say("Hello! I ")
            paused.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                if not late_reply:
                    raise
            await released.wait()
            yield Say("heard you.")
            yield AskDevin(words)

        voice.agent.turn = stream
        task = asyncio.create_task(voice.conversation.on_user_text("Hello"))
        await paused.wait()
        await voice.conversation.on_ptt(True)
        await voice.conversation.on_ptt(False)
        await cancelled.wait()
        released.set()
        await task
        assert voice.speech.spoken == [("agent", "Hello!", 1_000_000, False)]
        voice.speech.cancel_all.assert_awaited_once()
        voice.relay.handle_text.assert_not_awaited()

    asyncio.run(asyncio.wait_for(check(), timeout=2))


def test_barge_in_keeps_submitted_relay_work_running(voice):
    async def check():
        submitted, resume, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def handle_text(words):
            submitted.set()
            await resume.wait()
            finished.set()

        words = "A burrito please."
        voice.relay.handle_text.side_effect = handle_text
        voice.agent.events = [AskDevin(words)]
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(voice.conversation.on_user_text(words))
            await submitted.wait()
            await voice.conversation.on_ptt(True)
            resume.set()
            await finished.wait()
        voice.relay.handle_text.assert_awaited_once_with(words)

    asyncio.run(asyncio.wait_for(check(), timeout=2))


@pytest.mark.parametrize("failure", ["iterate", "close"])
def test_agent_turn_failure_logs_once_speaks_fallback_and_recovers(voice, caplog, failure):
    async def stream(words, status):
        if failure == "iterate":
            yield Say("Just a mo")
            raise OSError("stream interrupted")
        try:
            yield AskDevin(words)
        finally:
            raise OSError("stream close failed")

    async def check():
        normal_turn = voice.agent.turn
        voice.agent.turn = stream
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(voice.conversation.on_user_text("Get lunch."))
        assert " ".join(text for _, text, _, _ in voice.speech.spoken) == (
            "Sorry, I didn't catch that. Try again?"
        )
        assert len(caplog.records) == 1

        voice.agent.turn = normal_turn
        voice.agent.events = [Say("Welcome back!")]
        await voice.conversation.on_user_text("Hello?")
        assert voice.speech.spoken[-1][1] == "Welcome back!"

    asyncio.run(check())


@pytest.mark.parametrize("failure", ["iterate", "close_at_money_gate"])
def test_sdk_failure_discards_model_text_and_pending_handoff(voice, caplog, monkeypatch, failure):
    if failure == "iterate":
        client = FakeClient(chunk("The total is "), OSError("stream interrupted"))
    else:
        client = FakeClient(chunk("The total is $12!"))
        monkeypatch.setattr(FakeStream, "close", AsyncMock(side_effect=OSError("stream close failed")))
    voice.conversation.agent = FrontAgent(client, "test-model")

    asyncio.run(voice.conversation.on_user_text("How much is it?"))

    assert " ".join(text for _, text, _, _ in voice.speech.spoken) == (
        "Sorry, I didn't catch that. Try again?"
    )
    voice.relay.handle_text.assert_not_awaited()
    assert len(caplog.records) == 1


@pytest.mark.parametrize("words", ["Yes, place it.", "Confirm my order", "add fries and then place it"])
def test_spoken_approval_of_an_armed_cart_speaks_the_hold_reminder_and_sends_nothing(voice, words):
    voice.state["mood"] = "confirm"
    voice.relay.cart_pending = True
    voice.agent.events = [AskDevin(words)]
    asyncio.run(voice.conversation.on_user_text(words))
    assert voice.speech.spoken == [("agent", "Hold the button to order, or say cancel.", 1_000_000, False)]
    voice.relay.handle_text.assert_not_awaited()


def test_approval_rechecks_a_cart_that_arrived_during_the_agent_turn(voice):
    async def turn(words, status):
        voice.relay.cart_pending = True
        voice.state["mood"] = "confirm"
        yield AskDevin(words)

    voice.agent.turn = turn
    asyncio.run(voice.conversation.on_user_text("Yes."))
    assert voice.speech.spoken == [("agent", "Hold the button to order, or say cancel.", 1_000_000, False)]
    voice.relay.handle_text.assert_not_awaited()


def test_transcript_without_english_letters_is_never_sent_to_doordash(voice):
    voice.agent.events = [AskDevin("取消")]
    asyncio.run(voice.conversation.on_user_text("取消"))
    assert voice.speech.spoken == [("agent", "Sorry, I didn't catch that. Try again?", 1_000_000, False)]
    voice.relay.handle_text.assert_not_awaited()
