"""Reorder on the beaver (food_options.py): past orders as buttons, refusals with no Order button, and how the card
answers DevinDash. Reorder only (Dec 3): free text from DevinDash never becomes buttons."""
import asyncio

import pytest

from food_options import (CLOSE, FRESH_SECONDS, LIST_WORDS, NO_METHOD_LINE, NOT_SENT_METHOD, REFUSED, SAVED_PICK,
                          WORKING, WRONG_METHOD, DoorDashMemory, FirstUse, FoodChoices, ListFetch, Menu, PastOrder,
                          menu_from_state, page_plan, past_orders_line, spoken_choice, strip_options_lines)

LINE = ("Here are your last two lunch orders. Which one should I reorder?\n"
        "OPTIONS: 1) Copper Spit Rotisserie; Chicken salad, no cheese, extra onions; $16.40; Nov 21 | "
        "2) Pho Lantern; Chicken pho, no cilantro, extra lime; $15.75")
QUESTION = {"type": "state", "mood": "idle", "caption": "Which one should I reorder?",
            "options": ["Copper Spit Rotisserie", "Pho Lantern"],
            "option_items": ["Chicken salad, no cheese, extra onions", "Chicken pho, no cilantro, extra lime"],
            "prices": ["$16.40", "$15.75"], "option_dates": ["Nov 21", ""]}


def test_an_options_line_lists_past_orders_and_stays_out_of_the_spoken_text():
    orders = past_orders_line(LINE)
    assert orders == (PastOrder("Copper Spit Rotisserie", "Chicken salad, no cheese, extra onions", "$16.40", "Nov 21"),
                      PastOrder("Pho Lantern", "Chicken pho, no cilantro, extra lime", "$15.75", None))
    assert strip_options_lines(LINE) == "Here are your last two lunch orders. Which one should I reorder?"
    assert past_orders_line("OPTIONS: 1) Copper Spit Rotisserie; Chicken salad; $16.40; last ordered Nov 21")[0].last == "Nov 21"
    assert len(past_orders_line("OPTIONS: 1) Copper Spit Rotisserie; Chicken salad; $16.40")) == 1  # one is enough


@pytest.mark.parametrize("line", [
    "Which one? 1) Al pastor taco $4.50 2) Carnitas taco $4.75",                  # free text: never a menu here
    "OPTIONS: 1) Al pastor taco $4.50 | 2) Carnitas taco $4.75",                  # not restaurant; items; price
    "OPTIONS: 1) Copper Spit; Place the order; $16.40",                           # an order action is never a button
    "OPTIONS: 1) Copper Spit; Chicken salad; about sixteen dollars",              # a price must be a price
    "OPTIONS: 1) A; x; $1.00 | 2) B; y; $2.00 | 3) C; z; $3.00 | 4) D; w; $4.00",  # more than three
    "OPTIONS: 1) Pho Lantern; Chicken pho; $15.75 | 2) Pho Lantern; Chicken pho; $15.75",  # twins
    "OPTIONS: 1) Leaf & Grain; Grain bowl; $13.90; Nov 7; PICKUP; DELIVERY",           # pickup and delivery at once
    "OPTIONS: 1) Leaf & Grain; Grain bowl; Nov 7; PICKUP",                            # the price is never left out
])
def test_anything_else_is_not_a_list_of_past_orders(line):
    assert past_orders_line(line) is None


def test_an_options_entry_may_name_pickup_or_delivery_after_its_items():
    orders = past_orders_line("OPTIONS: 1) Brass Spit Rotisserie (12 Elm St); Half chicken, garlic sauce; $18.00; Nov 21; "
                              "DELIVERY | 2) Leaf & Grain; Grain bowl, add avocado; $13.90; Nov 7; Pick-up")
    assert [(o.restaurant, o.items, o.price, o.last, o.method) for o in orders] == [
        ("Brass Spit Rotisserie (12 Elm St)", "Half chicken, garlic sauce", "$18.00", "Nov 21", "delivery"),
        ("Leaf & Grain", "Grain bowl, add avocado", "$13.90", "Nov 7", "pickup")]
    # Read by its value, not its place: with no date, or before the date.
    no_date = past_orders_line("OPTIONS: 1) Leaf & Grain; Grain bowl; $13.90; PICKUP")[0]
    assert (no_date.price, no_date.last, no_date.method) == ("$13.90", None, "pickup")
    assert past_orders_line("OPTIONS: 1) Leaf & Grain; Grain bowl; $13.90; pickup; Nov 7")[0].last == "Nov 7"
    assert {o.method for o in past_orders_line(LINE)} == {None}  # a line without it still lists its orders


def test_a_restaurant_named_delivery_stays_a_restaurant():
    co = past_orders_line("OPTIONS: 1) Delivery Co; Burrito bowl; $12.10; Nov 2; delivery")[0]
    assert (co.restaurant, co.method) == ("Delivery Co", "delivery")
    # The restaurant and the items are never read as the method, even when one is only that word.
    shop = past_orders_line("OPTIONS: 1) Pick Up; Burrito bowl; $12.10; Nov 2; DELIVERY")[0]
    assert (shop.restaurant, shop.items, shop.method) == ("Pick Up", "Burrito bowl", "delivery")


def test_the_state_carries_each_orders_method_and_a_pick_names_the_one_you_chose():
    menu = menu_from_state({**QUESTION, "option_methods": ["delivery", ""]})
    assert [o.method for o in menu.options] == ["delivery", None]
    assert menu_from_state({**QUESTION, "option_methods": ["by drone", "pickup"]}).options[0].method is None
    assert spoken_choice(menu, 0, "pickup") == "Option 1, from Copper Spit Rotisserie, for pickup."


def test_only_the_launchers_state_fields_make_a_menu():
    menu = menu_from_state(QUESTION)
    assert [o.restaurant for o in menu.options] == ["Copper Spit Rotisserie", "Pho Lantern"]
    assert menu.options[1].last is None and menu.question == "Which one should I reorder?"
    assert menu_from_state({**QUESTION, "mood": "thinking"}) is None
    assert menu_from_state({"type": "state", "mood": "idle", "caption": LINE}) is None  # no caption is ever a menu
    assert menu_from_state({**QUESTION, "option_items": ["Place the order", "x"]}) is None
    assert spoken_choice(menu, 0) == "Option 1, from Copper Spit Rotisserie."


def test_the_working_screen_gets_what_you_asked_devins_step_the_time_and_the_phase():
    now = [100.0]
    food = FoodChoices(None, None, None, None, asked="Reorder my usual lunch", clock=lambda: now[0])
    first = food.frames([{"type": "state", "mood": "thinking", "caption": "Reorder my usual lunch"}])[-1]
    assert first == {"type": "food", "asked": "Reorder my usual lunch", "step": "Devin has your request", "phase": "working",
                     "elapsed": 0}  # its first caption repeats your words: not a step
    now[0] = 172.0
    step = food.frames([{"type": "state", "mood": "thinking", "caption": "Found your recent lunch orders."}])[-1]
    assert (step["step"], step["elapsed"]) == ("Found your recent lunch orders", 72)
    assert food.frames([{"type": "state", "mood": "idle", "caption": "Which one?"}])[-1]["type"] == "state"  # no wait
    food.frames([{"type": "transcript", "turn": 4, "text": "The pho please"}])
    again = food.frames([{"type": "state", "mood": "thinking", "caption": "The pho please"}])[-1]
    assert (again["asked"], again["step"], again["elapsed"]) == ("The pho please", "Devin has your request", 0)
    placing = food.frames([{"type": "state", "mood": "thinking", "caption": "Placing your order…"}])[-1]
    assert placing["phase"] == "placing"  # no Cancel, no "nothing ordered yet" on the device
    assert food.frames([{"type": "state", "mood": "thinking", "caption": "Discarding the cart…"}])[-1]["phase"] == "discarding"


def test_devindash_gets_only_the_frames_its_server_accepts_and_a_question_waits_longer():
    import socket
    import time
    import websockets
    from devindash import DevinDashSession

    async def scenario():
        got: list = []

        async def fake(ws):
            await ws.send('{"type": "state", "mood": "idle", "caption": "Which one should I reorder?"}')
            async for msg in ws:
                got.append(msg)

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        ended = asyncio.Event()

        async def on_exit():
            ended.set()

        async def to_device(frames):
            pass

        async with websockets.serve(fake, "127.0.0.1", port):
            session = DevinDashSession(f"ws://127.0.0.1:{port}", to_device, on_exit, idle_exit=0.5, question_exit=60)
            assert await session.open()
            for kind in ("menu", "choose", "row_target", "mute_toggle", "tap"):
                await session.from_device({"type": kind})
            started = time.monotonic()
            await asyncio.sleep(2.2)
            assert not ended.is_set()  # a question on screen: not the 0.5 s idle exit
            assert [m for m in got if "tap" in m] and not [m for m in got if any(k in m for k in ("menu", "choose", "row_"))]
            session._caption = ""  # the question went away: the usual idle exit
            await asyncio.wait_for(ended.wait(), 5)
            assert time.monotonic() - started > 2

    asyncio.run(scenario())


def test_the_real_orders_are_kept_and_a_signed_out_doordash_is_a_card_that_stays(tmp_path):
    """Dec 4, live: the DevinDash page showed a demo cart as the last order, and "reconnect DoorDash" went by as a line."""
    from food_options import SIGNED_OUT, DoorDashMemory

    memory = DoorDashMemory(tmp_path / "doordash.json")
    assert memory.last_cart() is None and DoorDashMemory(None).read() == {}  # nothing read yet: no last order
    food = FoodChoices(None, None, None, None, doordash=memory)
    food.frames([QUESTION])
    assert memory.last_cart() == {"items": [{"name": "Chicken salad, no cheese, extra onions", "quantity": 1}],
                                  "store": "Copper Spit Rotisserie"}
    out = FoodChoices(None, None, None, None, doordash=memory).frames(
        [{"type": "state", "mood": "idle", "caption": "DoorDash rejected the saved sign-in, so I can't read your orders."}])
    card = out[-1]
    assert card["question"] == SIGNED_OUT and card["options"] == ["OK"] and card["style"] == "refused"
    assert memory.read()["signed_out"] is True
    FoodChoices(None, None, None, None, doordash=memory).frames([QUESTION])  # a later read that works clears it
    assert memory.read()["signed_out"] is False


def test_a_touch_never_reaches_devindash_even_with_a_little_sound_but_words_do():
    """Dec 4, live Devin: a touch on the beaver carried 0.1 s of sound, DevinDash took it as you speaking and dropped
    the request it was sending to Devin. Only a turn you let go of after speaking (ptt_end) reaches it."""
    import json
    from devindash import DevinDashSession

    class FakeWs:
        def __init__(self):
            self.sent = []

        async def send(self, frame):
            self.sent.append(frame)

    async def scenario():
        async def nothing(*_):
            return None

        session = DevinDashSession("ws://unused", nothing, nothing)
        session._ws = FakeWs()
        for frame in ({"type": "ptt_start", "turn": 2}, b"\x00" * 3200, {"type": "ptt_cancel", "turn": 2}):
            await session.from_device(frame)
        assert session._ws.sent == []  # the touch: nothing at all
        for frame in ({"type": "ptt_start", "turn": 3}, b"\x01" * 3200, b"\x02" * 3200, {"type": "ptt_end", "turn": 3}):
            await session.from_device(frame)
        kinds = [json.loads(f)["type"] if isinstance(f, str) else "sound" for f in session._ws.sent]
        assert kinds == ["ptt_start", "sound", "sound", "ptt_end"]  # words: the whole turn, in order

    asyncio.run(scenario())


class Rig:
    """A FoodChoices with fake ends: what reaches the beaver, what DevinDash was told or sent, what the Mac's voice said."""

    def __init__(self, transcribe=True, voice_ok=True, **food):
        self.device, self.dash, self.frames_to_dash, self.voiced, self.heard, self.ended = [], [], [], [], [], []

        async def send(frames):
            self.device.extend(frames)

        async def say_to_dash(turn, pcm):
            self.dash.append((turn, pcm.decode()))

        async def voice(text):
            self.voiced.append(text)
            return text.encode() if voice_ok else None

        async def ears(pcm):
            return self.heard.pop(0) if self.heard else ""

        async def to_dash(frame):
            self.frames_to_dash.append(frame)

        async def end():
            self.ended.append(True)

        self.food = FoodChoices(send, say_to_dash, voice, ears if transcribe else None, to_dash=to_dash, end=end, **food)

    async def settle(self):
        for _ in range(20):
            await asyncio.sleep(0)

    def cards(self):
        return [f for f in self.device if isinstance(f, dict) and f.get("type") == "choice"]


def run(scenario):
    asyncio.run(scenario())


def test_past_orders_become_the_reorder_card_and_a_touch_answers_devindash():
    async def scenario():
        rig = Rig()
        out = rig.food.frames([QUESTION])
        assert out[0] is QUESTION  # DevinDash's own frame first, unchanged
        card = out[1]
        assert card["style"] == "reorder" and card["options"] == ["Copper Spit Rotisserie", "Pho Lantern", "Not now"]
        assert card["details"] == QUESTION["option_items"] + [""] and card["prices"] == ["$16.40", "$15.75", ""]
        assert card["dates"] == ["Nov 21", "", ""] and card["other"] is False and card["title"] == "Order again"  # + "Not now"
        assert card["methods"] == ["", "", ""] and card["loading"] is False  # Devin named no method: none preselected
        assert rig.food.frames([QUESTION]) == [QUESTION]  # the same question again: no second card
        assert await rig.food.from_device({"type": "choose", "id": card["id"], "index": 1, "method": "pickup"})
        await rig.settle()
        assert rig.dash == [(1_000_001, "Option 2, from Pho Lantern, for pickup.")]
        # The card goes and the waiting screen comes at once (Dec 4: the old question showed for a few seconds).
        assert CLOSE in rig.device and rig.device[-1]["mood"] == "thinking"
        assert not rig.food.shown and rig.food.asked == "Pickup from Pho Lantern"

    run(scenario)


def test_the_first_past_orders_card_marks_the_food_page_as_used(tmp_path):
    marker = tmp_path / "food_seen"
    first_use = FirstUse(marker)
    assert first_use.first and FirstUse().first  # no marker file (tests): always the first time
    food = FoodChoices(None, None, None, None, first_use=first_use)
    food.frames([{"type": "state", "mood": "working", "caption": "Looking at your past orders"}])
    assert first_use.first  # Devin working is not a use yet
    food.frames([QUESTION])
    assert not first_use.first and marker.exists()  # the page stops explaining itself from now on (Dec 4)


def test_a_refusal_has_no_order_button_cancel_discards_and_ok_hands_back():
    async def scenario():
        rig = Rig()
        refused_cart = {"type": "state", "mood": "idle", "caption": REFUSED, "total": "$21.30", "reorder_refused": REFUSED}
        note = rig.food.frames([refused_cart])[1]
        assert note["style"] == "refused" and note["question"] == REFUSED and note["options"] == ["Cancel"]
        await rig.food.from_device({"type": "choose", "id": note["id"], "index": 0})
        await rig.settle()
        assert rig.frames_to_dash == [{"type": "cancel"}] and rig.device[-1] == CLOSE and not rig.ended
        nothing = {"type": "state", "mood": "idle", "caption": "None of your past orders match.", "total": None,
                   "reorder_refused": REFUSED}
        note = rig.food.frames([nothing])[1]
        assert note["options"] == ["OK"] and note["question"] == REFUSED  # the rule, not Devin's sentence
        await rig.food.from_device({"type": "choose", "id": note["id"], "index": 0})
        await rig.settle()
        assert rig.ended == [True] and rig.frames_to_dash == [{"type": "cancel"}]  # nothing more sent to DevinDash

    run(scenario)


def test_the_card_goes_when_devindash_moves_on_and_a_late_touch_sends_nothing():
    async def scenario():
        rig = Rig()
        card = rig.food.frames([QUESTION])[1]
        moved_on = rig.food.frames([{"type": "state", "mood": "thinking", "caption": "Adding the same items..."}])
        assert moved_on[1] == CLOSE and moved_on[2]["type"] == "food"  # the card goes; the working screen's facts come
        assert await rig.food.from_device({"type": "choose", "id": card["id"], "index": 0})  # never reaches DevinDash
        await rig.settle()
        assert rig.dash == [] and rig.voiced == []

    run(scenario)


def test_your_own_words_on_the_card_are_a_draft_first():
    async def scenario():
        rig = Rig()
        card = rig.food.frames([QUESTION])[1]
        rig.heard.append("The rotisserie one")
        assert await rig.food.from_device({"type": "ptt_start", "turn": 7})
        assert await rig.food.from_device(b"\x01\x00" * 8000)
        assert await rig.food.from_device({"type": "ptt_end", "turn": 7})
        await rig.settle()
        assert rig.dash == []  # nothing went to DevinDash yet
        draft = rig.cards()[-1]
        assert draft["question"] == "The rotisserie one" and draft["options"] == ["Delete", "Send"]
        assert draft["compact"] is True and draft["other_label"] == "Redo" and "words" not in draft
        assert {"type": "transcript", "turn": 7, "text": ""} in rig.device  # "Writing down..." ends on the beaver
        await rig.food.from_device({"type": "choose", "id": draft["id"], "index": 0})  # Delete: the past orders are back
        await rig.settle()
        assert rig.cards()[-1] == card and rig.dash == []
        rig.heard.append("The rotisserie one")
        for frame in ({"type": "ptt_start", "turn": 8}, b"\x01\x00" * 8000, {"type": "ptt_end", "turn": 8}):
            await rig.food.from_device(frame)
        await rig.settle()
        await rig.food.from_device({"type": "choose", "id": rig.cards()[-1]["id"], "index": 1})  # Send
        await rig.settle()
        assert rig.dash == [(1_000_001, "The rotisserie one")] and CLOSE in rig.device and rig.device[-1]["mood"] == "thinking"

    run(scenario)


def test_without_a_card_or_without_ears_your_voice_goes_to_devindash_as_before():
    async def scenario():
        rig = Rig()
        assert not await rig.food.from_device({"type": "ptt_start", "turn": 1})  # no card up
        assert not await rig.food.from_device(b"\x01\x00" * 100)
        assert not await rig.food.from_device({"type": "ptt_end", "turn": 1})
        assert not await rig.food.from_device({"type": "cancel"}) and not await rig.food.from_device({"type": "tap"})
        deaf = Rig(transcribe=False)
        deaf.food.frames([QUESTION])
        assert not await deaf.food.from_device({"type": "ptt_start", "turn": 2})

    run(scenario)


def test_a_choice_that_could_not_be_sent_says_so_and_keeps_the_buttons():
    async def scenario():
        rig = Rig(voice_ok=False)
        card = rig.food.frames([QUESTION])[1]
        await rig.food.from_device({"type": "choose", "id": card["id"], "index": 1, "method": "delivery"})
        await rig.settle()
        again = rig.cards()[-1]
        assert rig.dash == [] and again["id"] != card["id"] and again["question"].startswith("Not sent. Try again")
        assert again["options"] == card["options"]

    run(scenario)


# ---- pickup or delivery on a touch (Dec 9)

def test_a_touch_on_a_past_order_must_name_pickup_or_delivery_or_nothing_is_sent():
    async def scenario():
        rig = Rig()
        card = rig.food.frames([{**QUESTION, "option_methods": ["pickup", ""]}])[1]
        assert card["methods"] == ["pickup", "", ""]  # each order's own method preselects the switch; unknown: none
        shown = card
        for method in (None, "drone", ""):
            await rig.food.from_device({"type": "choose", "id": shown["id"], "index": 0, "method": method})
            await rig.settle()
            assert rig.dash == [] and rig.voiced == []
            shown = rig.cards()[-1]
            assert shown["question"] == NOT_SENT_METHOD and shown["options"] == card["options"]
        await rig.food.from_device({"type": "choose", "id": shown["id"], "index": 0, "method": "delivery"})
        await rig.settle()
        assert rig.dash == [(1_000_001, "Option 1, from Copper Spit Rotisserie, for delivery.")]
        assert rig.food.asked == "Delivery from Copper Spit Rotisserie"  # the working screen's YOU ASKED FOR

    run(scenario)


def test_a_hold_on_a_cart_that_is_not_the_method_you_touched_never_reaches_devindash():
    """Sol, Dec 9: the touch reaches Devin as speech, so "for pickup" can be heard otherwise and a delivery cart can
    pass the launcher's own check. The lab remembers what the touch named and keeps the hold back."""
    async def scenario():
        rig = Rig()
        card = rig.food.frames([QUESTION])[1]
        await rig.food.from_device({"type": "choose", "id": card["id"], "index": 0, "method": "pickup"})
        await rig.settle()
        delivery = {"type": "state", "mood": "confirm", "caption": "...", "items_count": 1, "total": "$16.40",
                    "fulfillment": "delivery", "address": "Home"}
        hold = {"type": "confirm_hold", "id": 1_000_000_007, "total": "$16.40"}
        rig.food.frames([delivery])
        sent = len(rig.device)
        assert await rig.food.from_device(hold)  # kept back: never sent on to DevinDash
        await rig.settle()
        why = rig.cards()[-1]
        assert why["question"] == WRONG_METHOD.format(cart="delivery", chosen="pickup") and why["options"] == ["Cancel"]
        # The beaver draws cards only outside confirm: the cart goes first as not orderable, then the notice.
        disarmed = next(f for f in rig.device[sent:] if f.get("type") == "state")
        assert disarmed["mood"] == "idle" and "fulfillment" not in disarmed and "address" not in disarmed
        again = rig.food.frames([delivery])  # DevinDash repeats the same cart: still no Order, the notice stays
        assert [f["mood"] for f in again if f.get("type") == "state"] == ["idle"] and CLOSE not in again
        assert rig.food.card is why
        # Words DevinDash drops ("yes, order it" on the cart gets the hold reminder, Devin hears nothing) leave the
        # touch's method in force (Sol, Dec 9).
        rig.food.frames([{"type": "transcript", "turn": 4, "text": "Yes, order it."}, delivery])
        assert await rig.food.from_device(hold)
        await rig.settle()
        why = rig.cards()[-1]
        await rig.food.from_device({"type": "choose", "id": why["id"], "index": 0})
        await rig.settle()
        assert rig.frames_to_dash == [{"type": "cancel"}]  # Cancel discards that cart
        refused = {**delivery, "mood": "idle", "fulfillment": None, "address": None, "reorder_refused": NO_METHOD_LINE}
        note, sent = rig.food.frames([refused])[1], len(rig.device)
        assert await rig.food.from_device(hold)  # no checked cart: kept back too
        await rig.settle()
        assert rig.device[sent:] == [] and rig.food.card is note  # the launcher's own reason stays, Cancel and all
        rig.food.frames([{**delivery, "fulfillment": "pickup", "pickup_from": "12 Elm St"}])
        assert not await rig.food.from_device(hold)  # the pickup you touched: DevinDash gets the hold
        # Words Devin gets can change it ("make it delivery", Sahar's decision 5): from then on the hold is theirs.
        rig.food.frames([{"type": "transcript", "turn": 5, "text": "Make it delivery instead."},
                         {**WORKING, "caption": "Updating your order…", "relay_busy": True}, delivery])
        assert not await rig.food.from_device(hold)

    run(scenario)


# ---- the DevinDash page

NOW = 1_765_300_000  # Unix seconds, for how old a list is
FREE = {"type": "state", "mood": "idle", "caption": "", "items_count": 0, "total": None, "relay_busy": False}
FRESH_LIST = {**QUESTION, "options_at": NOW - 600, "option_methods": ["pickup", "delivery"], "relay_busy": False}
LISTING = {**FREE, "mood": "thinking", "caption": LIST_WORDS, "relay_busy": True}


@pytest.mark.parametrize("state, listing, saved_at, plan", [
    (None, False, None, None),                                                  # DevinDash said nothing
    (FRESH_LIST, False, None, "show"),                                          # its own list, 10 minutes old
    ({**FRESH_LIST, "options_at": NOW - FRESH_SECONDS}, False, None, "fetch"),  # one day old
    ({**FREE, "caption": "Same sauce?", "options_at": NOW - 600}, False, NOW - 600, "show"),  # Sol 7b: held, saved
    (FREE, False, NOW - 600, "show"),                                           # the order ended; the saved one is fresh
    (FREE, False, NOW - FRESH_SECONDS - 1, "fetch"),
    (FREE, False, None, "fetch"),
    ({**FREE, "mood": "error", "caption": "I lost Devin for a moment."}, False, None, "fetch"),
    ({**FREE, "mood": "confirm", "total": "$18.40", "items_count": 1}, False, NOW - 600, "as_is"),  # words change a cart
    ({**FREE, "total": "$18.40", "items_count": 1, "reorder_refused": REFUSED}, False, None, "as_is"),
    # A cart whose summary missed its total and items (review, Dec 9): words would still change it.
    ({**FREE, "caption": "A cart.", "cart_pending": True}, False, None, "as_is"),
    ({**FREE, "caption": "A cart.", "cart_pending": True}, False, NOW - 600, "as_is"),
    ({**FREE, "mood": "ordered", "total": "$18.40"}, False, NOW - 600, "as_is"),
    ({**FREE, "relay_busy": True}, False, NOW - 600, "wait"),                    # Sol 7a: the discard after a dry run
    (LISTING, True, None, "wait"),                                              # the lab's list request in flight
    ({**LISTING, "caption": "Option 1, from Pho Lantern, for pickup."}, False, NOW - 600, "as_is"),  # Devin on your pick
    ({**FREE, "caption": "Couldn't discard the cart. Say cancel to retry.", "relay_busy": True}, False, None, "as_is"),
])
def test_page_plan(state, listing, saved_at, plan):
    assert page_plan(state, now=NOW, listing=listing, saved_at=saved_at) == plan


def _memory(tmp_path, at, orders=None) -> DoorDashMemory:
    memory = DoorDashMemory(tmp_path / "doordash.json")
    memory.orders(Menu("Which one?", orders or menu_from_state(FRESH_LIST).options), at)
    return memory


def _page(**food) -> Rig:
    return Rig(page=True, wall=lambda: NOW, **food)


def test_a_saved_list_is_fresh_for_a_day(tmp_path):
    memory = _memory(tmp_path, NOW)
    assert not memory.page(NOW + 86400 - 1)["stale"]
    assert memory.page(NOW + 86400)["stale"]


def test_the_saved_list_keeps_each_orders_method_and_when_devin_sent_it(tmp_path):
    memory = _memory(tmp_path, NOW - 600)
    orders, at = memory.saved()
    assert at == NOW - 600 and [(o.restaurant, o.method) for o in orders] == [
        ("Copper Spit Rotisserie", "pickup"), ("Pho Lantern", "delivery")]
    memory.signed_out()
    assert memory.saved() is None and memory.read()["at"] == NOW - 600  # a sign-out never makes old orders look new
    memory.empty(NOW)
    assert memory.saved() == ((), NOW) and memory.last_cart() is None  # Devin found none: kept as none
    (tmp_path / "doordash.json").write_text('{"orders": [{"restaurant": "Pho Lantern", "items": "Chicken pho", '
                                            '"price": "$15.75", "last": "Nov 2"}], "at": 1765290000.5}')
    old = memory.saved()  # a file from before methods: still read, the method unknown
    assert old[0][0].method is None and old[1] == 1765290000
    assert DoorDashMemory(None).saved() is None


def test_a_fresh_list_in_devindash_shows_at_once_and_devin_is_asked_nothing():
    async def scenario():
        rig = _page()
        assert rig.food.frames([FRESH_LIST]) == [FRESH_LIST]  # nothing of the lab's until the page decides
        assert rig.food.plan_page() == "show"
        await rig.food.open_page("show")
        card = rig.cards()[-1]
        assert card["methods"] == ["pickup", "delivery", ""] and card["loading"] is False
        await rig.food.from_device({"type": "choose", "id": card["id"], "index": 1, "method": "delivery"})
        await rig.settle()
        assert rig.dash == [(1_000_001, "Option 2, from Pho Lantern, for delivery.")]  # DevinDash holds the list

    run(scenario)


def test_a_fresh_saved_list_shows_after_the_order_ended_and_a_pick_names_the_order_in_full(tmp_path):
    """No Devin message to reopen a fresh list, even after an order ended or a restart. DevinDash no
    longer holds the list, so the words name the order in full and the launcher puts the saved list back (SAVED_PICK)."""
    async def scenario(state, said):
        rig = _page(doordash=_memory(tmp_path, NOW - 1800, (
            PastOrder("Copper Spit Rotisserie (12 Elm St)", "Chicken salad, no cheese", "$16.40", "Nov 21", "pickup"),
            PastOrder("Pho Lantern", "Chicken pho", None, None, "delivery"))))
        rig.food.frames([state])
        assert rig.food.plan_page() == "show"
        await rig.food.open_page("show")
        card = rig.cards()[-1]
        assert card["options"][0] == "Copper Spit Rotisserie (12 Elm St)" and card["methods"] == ["pickup", "delivery", ""]
        await rig.food.from_device({"type": "choose", "id": card["id"], "index": 0, "method": "pickup"})
        await rig.settle()
        assert rig.voiced == [said] and rig.dash == [(1_000_001, said)]

    full = ("Option 1 of my recent orders: Copper Spit Rotisserie (12 Elm St), Chicken salad, no cheese, $16.40, "
            "last ordered Nov 21. Reorder exactly that, for pickup.")
    run(lambda: scenario(FREE, full))
    assert SAVED_PICK.search(full)
    # Devin asked something after a pick (Sol 7b): DevinDash still holds that same list, so its number is enough.
    run(lambda: scenario({**FREE, "caption": "Same sauce?", "options_at": NOW - 1800},
                         "Option 1, from Copper Spit Rotisserie (12 Elm St), for pickup."))


def test_without_a_fresh_list_devin_is_asked_once_under_the_saved_rows_dimmed(tmp_path):
    async def scenario():
        memory, fetch = _memory(tmp_path, NOW - FRESH_SECONDS - 60), ListFetch()
        rig = _page(doordash=memory, fetch=fetch)
        rig.food.frames([FREE])
        assert rig.food.plan_page() == "fetch"
        await rig.food.open_page("fetch")
        status, dim = rig.device
        assert status["type"] == "food" and status["phase"] == "listing" and status["asked"] == ""
        assert dim["loading"] is True and dim["options"] == ["Copper Spit Rotisserie", "Pho Lantern", "Not now"]
        assert rig.voiced == [LIST_WORDS] and len(rig.dash) == 1 and fetch.listing  # the loading screen came first
        out = rig.food.frames([LISTING])
        assert CLOSE not in out and out[-1]["phase"] == "listing"  # Devin at work: the dim rows stay
        await rig.food.from_device({"type": "choose", "id": dim["id"], "index": 0, "method": "pickup"})
        await rig.settle()
        assert len(rig.dash) == 1  # a dim row is not a pick
        out = rig.food.frames([{**FRESH_LIST, "options_at": NOW - 5}])  # the same orders, sent just now
        card = out[1]
        assert card["id"] != dim["id"] and card["loading"] is False  # a new card: the device's touch guard starts over
        assert not rig.food.loading and not fetch.listing and memory.saved()[1] == NOW - 5

    run(scenario)


def test_with_nothing_saved_the_working_screen_gets_your_past_orders_and_close_is_free():
    async def scenario():
        rig = _page()
        rig.food.frames([FREE])
        await rig.food.open_page(rig.food.plan_page())
        assert rig.device == [rig.food.status("", "listing"), WORKING] and rig.voiced == [LIST_WORDS]
        assert rig.food.loading  # what device_link reads: Close here only leaves, never a cancel

    run(scenario)


def test_a_busy_devindash_is_waited_on_and_asked_once_when_it_is_free():
    """Sol 7a: after a dry run the cart is discarded silently, the state reads idle with nothing in it, and DevinDash
    drops any words. The page waits, then asks once."""
    async def scenario():
        rig = _page()
        discarding = {**FREE, "relay_busy": True}
        rig.food.frames([discarding])
        assert rig.food.plan_page() == "wait"
        await rig.food.open_page("wait")
        rig.food.frames([discarding])
        await rig.settle()
        assert rig.voiced == [] and rig.device[-1] == WORKING
        rig.food.frames([FREE])
        await rig.settle()
        assert rig.voiced == [LIST_WORDS] and len(rig.dash) == 1
        rig.food.frames([FREE])  # the same state again before DevinDash has the words: not a second request
        await rig.settle()
        assert len(rig.dash) == 1

    run(scenario)


def test_a_waited_on_devindash_that_comes_free_holding_a_cart_is_never_asked_for_the_list():
    """Words over a cart change the order, even a cart whose summary missed its total and items (review, Dec 9)."""
    async def scenario():
        rig = _page()
        rig.food.frames([{**FREE, "relay_busy": True}])
        await rig.food.open_page(rig.food.plan_page())
        rig.food.frames([{**FREE, "caption": "A cart.", "cart_pending": True}])
        await rig.settle()
        assert rig.voiced == [] and rig.dash == [] and not rig.food.loading

    run(scenario)


def test_a_reopen_during_the_list_request_waits_for_the_same_answer():
    async def scenario():
        fetch = ListFetch(listing=True)
        rig = _page(fetch=fetch)
        rig.food.frames([LISTING])
        assert rig.food.plan_page() == "wait"
        await rig.food.open_page("wait")
        out = rig.food.frames([LISTING])
        assert out[-1]["phase"] == "listing" and rig.dash == []
        out = rig.food.frames([{**FRESH_LIST, "options_at": NOW - 5}])
        assert out[1]["style"] == "reorder" and not fetch.listing and rig.dash == []

    run(scenario)


def test_refresh_can_get_the_background_answer_while_the_board_is_going_away(tmp_path):
    async def scenario():
        fetch = ListFetch()
        memory = _memory(tmp_path, NOW - 600)
        memory.mark_stale()
        background = _page(fetch=fetch, doordash=memory)
        background.food.frames([FREE])
        await background.food.open_page(background.food.plan_page(refresh=True))
        page = _page(fetch=fetch, doordash=memory)
        page.food.frames([LISTING])
        plan = page.food.plan_page(refresh=True)
        assert plan == "wait"
        for rig in (background, page):
            rig.food.frames([{**FRESH_LIST, "options_at": NOW}])
        await page.food.open_page(plan)
        assert not page.food.loading and not page.cards()[-1]["loading"]
        assert len(background.dash) == 1 and not page.dash

    run(scenario)


def test_a_list_request_that_brings_no_list_rests_the_swipes(tmp_path):
    async def scenario():
        fetch = ListFetch()
        rig = _page(fetch=fetch, doordash=_memory(tmp_path, NOW - FRESH_SECONDS - 60), clock=lambda: 500.0)
        rig.food.frames([FREE])
        await rig.food.open_page("fetch")
        rig.food.frames([LISTING])
        out = rig.food.frames([{**FREE, "caption": "Which city are you in?"}])
        assert out[1] == CLOSE  # the dim rows go; Devin's words show with Close
        assert not rig.food.loading and not fetch.listing and fetch.resting(530.0) and not fetch.resting(561.0)
        assert len(rig.dash) == 1

    run(scenario)


def test_no_match_to_the_list_request_is_kept_as_none_and_shown_again_without_asking(tmp_path):
    async def scenario():
        memory = DoorDashMemory(tmp_path / "doordash.json")
        rig = _page(doordash=memory)
        rig.food.frames([FREE])
        await rig.food.open_page("fetch")
        out = rig.food.frames([LISTING, {**FREE, "caption": "None of your orders match.", "reorder_refused": REFUSED}])
        assert memory.saved() == ((), NOW) and out[-1]["options"] == ["OK"]
        again = _page(doordash=memory)
        again.food.frames([FREE])
        assert again.food.plan_page() == "show"
        await again.food.open_page("show")
        assert again.cards()[-1]["question"] == REFUSED and again.cards()[-1]["options"] == ["OK"]
        assert again.dash == []

    run(scenario)


def test_not_now_on_the_dim_rows_leaves_and_the_request_goes_on(tmp_path):
    async def scenario():
        fetch = ListFetch()
        rig = _page(fetch=fetch, doordash=_memory(tmp_path, NOW - FRESH_SECONDS - 60))
        rig.food.frames([FREE])
        await rig.food.open_page("fetch")
        dim = rig.cards()[-1]
        await rig.food.from_device({"type": "choose", "id": dim["id"], "index": 2})
        await rig.settle()
        assert rig.ended == [True] and fetch.listing and rig.frames_to_dash == []  # no cancel: the list still comes

    run(scenario)


def test_a_cart_or_devin_at_work_on_your_pick_shows_as_it_is():
    async def scenario():
        rig = _page()
        picking = {**LISTING, "caption": "Option 1, from Pho Lantern, for pickup."}
        rig.food.frames([picking])
        assert rig.food.plan_page() == "as_is"
        await rig.food.open_page("as_is")
        assert rig.device[-1]["type"] == "food" and rig.device[-1]["phase"] == "working" and rig.voiced == []

    run(scenario)


def test_a_list_request_that_failed_stays_one_failed_try_whichever_session_sees_it_first():
    """Two beavers, or a voice session next to the page: the failure must not start a second request."""
    async def scenario():
        fetch = ListFetch()
        page = _page(fetch=fetch)
        page.food.frames([FREE])
        await page.food.open_page("fetch")
        other = Rig(fetch=fetch)  # not the page: a session for your own words
        failed = {**FREE, "caption": "Which city are you in?"}
        for rig in (page, other):
            rig.food.frames([LISTING])
        other.food.frames([failed])  # it sees DevinDash free first
        page.food.frames([failed])
        await page.settle()
        assert len(page.dash) == 1 and fetch.failed is not None and not fetch.listing and not page.food.loading

    run(scenario)
