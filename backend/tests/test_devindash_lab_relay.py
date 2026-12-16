"""The money path with the lab's patches on: OrderRelay after devindash_lab.install(), with a fake Devin and a fake
summary. install() patches the modules it loads, so it runs in a child process and this test process keeps the code
as it is (see test_devindash_lab.py). The question each run answers: did CONFIRM ORDER (send_confirm) go to Devin?"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from food_options import NO_METHOD, NO_METHOD_LINE, REFUSED, WRONG_METHOD

BACKEND = Path(__file__).resolve().parents[1]

RELAY = r'''
import asyncio
import json
import re
import sys
import time
from decimal import Decimal
from pathlib import Path

sys.dont_write_bytecode = True
BACKEND, OUT = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(BACKEND))
import devindash_lab
devindash_lab.install(BACKEND)
import llm
import order
import server
from config import Config
from food_options import FRESH_SECONDS, LIST_WORDS, DoorDashMemory, Menu, page_plan, past_orders_line
from turns import TurnBuffer

OFFER = ("OPTIONS: 1) Brass Spit Rotisserie (12 Elm St); Half chicken, garlic sauce; $18.00; Nov 21; DELIVERY | "
         "2) Leaf & Grain; Grain bowl, add avocado; $13.90; Nov 7; PICKUP")
FOR_PICKUP = "Option 1, from Brass Spit Rotisserie (12 Elm St), for pickup."
PICKUP = "PICKUP FROM: Brass Spit Rotisserie · 12 Elm St, Example City"
DELIVER = "DELIVER TO: Home"
LEMONADE = "Updated cart: I added a lemonade.\nFINAL TOTAL: $21.90"


def cart(method_line, total="18.40"):
    lines = ["Brass Spit Rotisserie, ready in 15 min.", "ITEMS: 1x Half chicken (garlic sauce)",
             "REORDER OF: Brass Spit Rotisserie (12 Elm St) · Nov 21", method_line, f"FINAL TOTAL: ${total}"]
    return "\n".join(line for line in lines if line)


class Devin:
    def __init__(self):
        self.sent, self.confirms = [], []

    async def send(self, text, framing=None):
        self.sent.append(text)

    async def send_confirm(self, total):
        self.confirms.append(str(total))


class Summaries:
    """A cart at the reply's last dollar amount, or the placed order. `items` False: a summary that missed the cart's
    items, as the summary model can (live, Dec 4)."""

    def __init__(self, items=True):
        self.items = items

    async def summarize(self, text):
        if "placed" in text:
            return llm.Summary("Your order is placed.", "placed", None, None, [], "15 min", "Brass Spit Rotisserie")
        if "discarded" in text:
            return llm.Summary("The cart is empty.", "discarded", None, None, [], None)
        total = Decimal(re.findall(r"\$(\d+(?:\.\d+)?)", text)[-1])
        items = [llm.Item("Half chicken", 1)] if self.items else []
        return llm.Summary("A cart.", "cart", total, f"${total}", items, "15 min", "Brass Spit Rotisserie")


def last_speech(frames):
    return [f for f in frames if f["type"] == "speak"][-1]


async def hold(relay, frames):
    """The device on the cart screen: it hears the last thing it was told out, then holds Order for it."""
    said = last_speech(frames)["id"]
    await relay.handle_client({"type": "speak_done", "id": said})
    await relay.handle_client({"type": "confirm_hold", "id": said, "total": relay.displayed_total})


async def hold_once(relay, frames, devin):
    await hold(relay, frames)
    return {}


async def hold_twice_then_placed(relay, frames, devin):
    await hold(relay, frames)
    await hold(relay, frames)
    await relay.handle_group("Your order is placed.")
    return {}


async def restated_while_placing(relay, frames, devin):
    await hold(relay, frames)  # live: CONFIRM ORDER sent, the order is being placed
    await relay.handle_group(cart(""))  # Devin repeats the cart without its PICKUP FROM line while placing
    placing = relay.state_payload()
    await relay.handle_group("Your order is placed.")
    return {"placing": placing}


async def armed_past_the_lab(relay, frames, devin):
    # A way to arm the hold that the lab does not gate (order.py's own _present_cart): the hold still orders nothing.
    await order.OrderRelay._present_cart.__wrapped__(relay, Decimal(relay.displayed_total[1:]))
    armed = relay.presentation_id is not None
    await hold(relay, frames)
    return {"armed": armed}


async def make_it_delivery(relay, frames, devin):
    heard = last_speech(frames)["id"]  # the pickup cart, armed and heard
    await relay.handle_client({"type": "speak_done", "id": heard})
    await relay.handle_text("Make it delivery instead.")  # no conversation in front: straight to the relay
    await relay.handle_client({"type": "confirm_hold", "id": heard, "total": "$18.40"})
    before = list(devin.confirms)
    await relay.handle_group(cart(DELIVER, "24.10"))
    redone = relay.state_payload()
    await hold(relay, frames)
    return {"confirms_before_the_new_cart": before, "redone": redone}


def relay_with(frames, invalid, devin, dry_run=False, clock=lambda: 100.0, summaries=None):
    async def emit(frame):
        frames.append(frame)
        if not server.valid_message(frame, "server_to_client"):  # what the server checks before sending
            invalid.append(frame)

    cfg = Config("", "", "", "", None, orders_log=str(OUT / "orders.jsonl"), dry_run=dry_run)
    return order.OrderRelay(cfg, devin, summaries or Summaries(), TurnBuffer(), emit, clock=clock)


async def run(words, reply, latest=None, then=hold_once):
    frames, invalid, devin = [], [], Devin()
    relay = relay_with(frames, invalid, devin)
    await relay.handle_text("Get my usual lunch again")
    await relay.handle_group(OFFER)
    offer = relay.state_payload()
    await relay.handle_text(words)
    thinking = relay.state_payload()
    await relay.handle_group(reply, latest)
    shown = relay.state_payload()
    extra = await then(relay, frames, devin)
    return {"confirms": devin.confirms, "sent": devin.sent, "offer": offer, "thinking": thinking, "shown": shown,
            "spoken": [f["text"] for f in frames if f["type"] == "speak"], "invalid": invalid, **extra}


async def list_again_after_a_pick():
    """A pick, then a question from Devin, then the page asks for the list again (Sol 7b)."""
    frames, invalid, devin = [], [], Devin()
    relay = relay_with(frames, invalid, devin)
    await relay.handle_text("Get my usual lunch again")
    await relay.handle_group(OFFER)
    await relay.handle_text(FOR_PICKUP)
    await relay.handle_group("Same garlic sauce as last time?")
    asked = relay.state_payload()
    await relay.handle_text(LIST_WORDS)
    await relay.handle_group(OFFER)  # the very same list
    return {"asked": asked, "listed": relay.state_payload(), "invalid": invalid, "confirms": devin.confirms}


SAVED_PICK_WORDS = ("Option 1 of my recent orders: Brass Spit Rotisserie (12 Elm St), Half chicken, garlic sauce, "
                    "$18.00, last ordered Nov 21. Reorder exactly that, for pickup.")


async def saved_pick(age):
    """A restart (a new relay, no list held), then a pick from the list the lab saved `age` seconds ago."""
    saved_at = int(time.time()) - age
    DoorDashMemory(OUT / "doordash.json").orders(Menu("Which one?", past_orders_line(OFFER)), saved_at)
    frames, invalid, devin = [], [], Devin()
    relay = relay_with(frames, invalid, devin)
    await relay.handle_text(SAVED_PICK_WORDS)
    thinking = relay.state_payload()
    await relay.handle_group(cart(PICKUP))
    shown = relay.state_payload()
    await hold(relay, frames)
    return {"saved_at": saved_at, "thinking": thinking, "shown": shown, "sent": devin.sent, "confirms": devin.confirms,
            "invalid": invalid}


async def cart_without_items():
    """A cart whose summary missed its items: no total and no items on the state, and words would still change it."""
    frames, invalid, devin = [], [], Devin()
    relay = relay_with(frames, invalid, devin, summaries=Summaries(items=False))
    await relay.handle_text("Get my usual lunch again")
    await relay.handle_group(OFFER)
    offer = relay.state_payload()
    await relay.handle_text(FOR_PICKUP)
    await relay.handle_group(cart(PICKUP))
    shown = relay.state_payload()
    return {"offer": offer, "shown": shown, "plan": page_plan(shown, now=time.time()), "invalid": invalid,
            "confirms": devin.confirms}


async def silent_discard_ends():
    """A dry run, its result screen, then the silent discard (Sol 7a): the state says when DevinDash is free again."""
    now = [100.0]
    frames, invalid, devin = [], [], Devin()
    relay = relay_with(frames, invalid, devin, dry_run=True, clock=lambda: now[0])
    await relay.handle_text("Get my usual lunch again")
    await relay.handle_group(OFFER)
    await relay.handle_text(FOR_PICKUP)
    await relay.handle_group(cart(PICKUP))
    await hold(relay, frames)
    result = relay.state_payload()
    now[0] += 11  # the result screen's time is up
    await relay.handle_timer()
    states = [f for f in frames if f["type"] == "state"]
    discarding = states[-1]
    await relay.handle_group("Done, the cart is discarded.")
    states = [f for f in frames if f["type"] == "state"]
    return {"result": result, "discarding": discarding, "after": states[-1], "invalid": invalid,
            "confirms": devin.confirms}


async def main():
    runs = {
        "list_again_after_a_pick": list_again_after_a_pick(),
        "saved_pick": saved_pick(600),
        "saved_pick_just_past_3_hours": saved_pick(FRESH_SECONDS + 45),
        "saved_pick_too_old": saved_pick(FRESH_SECONDS + 3600),
        "cart_without_items": cart_without_items(),
        "silent_discard_ends": silent_discard_ends(),
        "pickup": run(FOR_PICKUP, cart(PICKUP), then=hold_twice_then_placed),
        "delivery_cart_for_pickup": run(FOR_PICKUP, cart(DELIVER)),
        "no_method_line": run(FOR_PICKUP, cart("")),
        "no_method_in_the_words": run("Option 1, from Brass Spit Rotisserie (12 Elm St).", cart(PICKUP)),
        "two_carts": run(FOR_PICKUP, cart(PICKUP) + "\n" + LEMONADE, LEMONADE),
        "two_carts_second_without_its_line": run(FOR_PICKUP, cart(PICKUP) + "\n" + cart("", "21.90"),
                                                 cart("", "21.90")),
        "armed_past_the_lab": run(FOR_PICKUP, cart(DELIVER), then=armed_past_the_lab),
        "line_after_the_total": run(FOR_PICKUP, cart(PICKUP) + "\nPickup was unavailable, so I set it up as "
                                    "delivery:\n" + DELIVER),
        "loose_total_after_the_verified_one": run(FOR_PICKUP, cart(DELIVER, "24.10") + "\nFor pickup instead:\n"
                                                  + cart(PICKUP).replace("FINAL TOTAL: $", "FINAL TOTAL: ")),
        "make_it_delivery": run(FOR_PICKUP, cart(PICKUP), then=make_it_delivery),
        "restated_while_placing": run(FOR_PICKUP, cart(PICKUP), then=restated_while_placing),
    }
    print(json.dumps({name: await scenario for name, scenario in runs.items()}))


asyncio.run(main())
'''


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    out = tmp_path_factory.mktemp("relay")
    done = subprocess.run([sys.executable, "-c", RELAY, str(BACKEND), str(out)], capture_output=True, text=True,
                          timeout=120, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_only_a_cart_stating_the_chosen_method_reaches_confirm(runs):
    assert runs["pickup"]["confirms"] == ["18.40"]  # held twice, ordered once
    refused = {
        "delivery_cart_for_pickup": WRONG_METHOD.format(cart="delivery", chosen="pickup"),
        "no_method_line": NO_METHOD_LINE,
        "no_method_in_the_words": NO_METHOD,
        "two_carts": REFUSED,  # the lemonade cart has no lines of its own; the first cart's do not count for it
        "two_carts_second_without_its_line": NO_METHOD_LINE,
        "armed_past_the_lab": WRONG_METHOD.format(cart="delivery", chosen="pickup"),
        # Review, Dec 9: Devin switched the pickup cart to delivery after its total; the relay verified the total.
        "line_after_the_total": NO_METHOD_LINE,
        # Review, Dec 9: the relay verified the delivery cart's $24.10; a pickup cart came after, "FINAL TOTAL: 18.40".
        "loose_total_after_the_verified_one": REFUSED,
    }
    for name, why in refused.items():
        shown = runs[name]["shown"]
        assert runs[name]["confirms"] == [], name
        assert shown["mood"] == "idle" and shown["reorder_refused"] == why and "fulfillment" not in shown, name
    assert runs["armed_past_the_lab"]["armed"]  # the hold was armed, and the order was still refused at the hold


def test_changing_to_delivery_drops_the_pickup_hold_and_only_the_new_cart_orders(runs):
    changed = runs["make_it_delivery"]
    assert changed["sent"][-1] == "Make it delivery instead."
    assert changed["confirms_before_the_new_cart"] == [] and changed["confirms"] == ["24.10"]
    redone = changed["redone"]
    assert redone["mood"] == "confirm" and redone["fulfillment"] == "delivery" and redone["address"] == "Home"
    assert "pickup_from" not in redone
    assert changed["spoken"][-1].endswith(", arriving in 15 min. Delivery to Home. Hold the button to order.")


def test_a_pickup_cart_says_pickup_on_the_screen_and_in_the_words(runs):
    pickup = runs["pickup"]
    assert pickup["sent"][1] == "Option 1, from Brass Spit Rotisserie (12 Elm St), for pickup."
    shown = pickup["shown"]
    assert (shown["mood"], shown["fulfillment"]) == ("confirm", "pickup")
    assert shown["pickup_from"] == "12 Elm St, Example City"
    assert shown["reorder_of"] == "Brass Spit Rotisserie (12 Elm St)" and "address" not in shown
    presented = next(text for text in pickup["spoken"] if "Hold the button" in text)
    assert presented.endswith(", ready in 15 min. Pickup at 12 Elm St, Example City. Hold the button to order.")
    assert pickup["spoken"][-1] == "Ordered for pickup from Brass Spit Rotisserie. Ready in 15 min."


def test_the_state_says_each_orders_method_when_the_list_came_and_whether_devin_is_busy(runs):
    offer, thinking = runs["pickup"]["offer"], runs["pickup"]["thinking"]
    assert offer["option_methods"] == ["delivery", "pickup"] and offer["relay_busy"] is False
    assert isinstance(offer["options_at"], int) and offer["options_at"] == thinking["options_at"]
    assert thinking["mood"] == "thinking" and thinking["relay_busy"] is True
    assert all(run["invalid"] == [] for run in runs.values())  # every frame passes the lab's protocol copy


def test_asking_for_the_list_again_after_a_pick_shows_the_list(runs):
    """Sol 7b: the same OPTIONS line after a pick was taken for a late repeat and the relay sat on "thinking" until it
    lost Devin. The list request ends the pick, so the list that comes back is an offer again."""
    again = runs["list_again_after_a_pick"]
    assert again["asked"]["mood"] == "idle" and "options" not in again["asked"] and "options_at" in again["asked"]
    listed = again["listed"]
    assert listed["mood"] == "idle" and listed["options"] == ["Brass Spit Rotisserie (12 Elm St)", "Leaf & Grain"]


def test_a_pick_from_the_saved_list_puts_it_back_and_only_its_cart_orders(runs):
    """Decision 4: a fresh saved list is picked from with no list from Devin first (one message, the cart). The relay
    takes that saved list as its offer again, so the cart is checked against the order the words name."""
    saved = runs["saved_pick"]
    assert saved["sent"] == [saved["sent"][0]] and saved["sent"][0].startswith("Option 1 of my recent orders:")
    assert saved["thinking"]["options_at"] == saved["saved_at"]
    assert saved["shown"]["fulfillment"] == "pickup" and saved["shown"]["reorder_of"] == "Brass Spit Rotisserie (12 Elm St)"
    assert saved["confirms"] == ["18.40"]
    # Review, Dec 9: a card put up just before the 3-hour mark reaches DevinDash as words a little after it.
    late = runs["saved_pick_just_past_3_hours"]
    assert late["thinking"]["options_at"] == late["saved_at"] and late["confirms"] == ["18.40"]
    # Dec 15: a stale list is still put back (the page opens it at once and offers Refresh), and its cart orders.
    old = runs["saved_pick_too_old"]
    assert old["thinking"]["options_at"] == old["saved_at"] and old["confirms"] == ["18.40"]


def test_the_state_says_devindash_is_free_once_the_silent_discard_ends(runs):
    """Sol 7a: after a dry run the discard is silent; the relay said nothing when it ended, so the last state read busy
    (with a list that was gone) and a page opened later waited for good."""
    ended = runs["silent_discard_ends"]
    assert ended["result"]["mood"] == "ordered" and ended["confirms"] == []  # a dry run: nothing sent to order
    assert ended["discarding"]["relay_busy"] is True and ended["discarding"]["mood"] == "idle"
    after = ended["after"]
    assert after["relay_busy"] is False and after["mood"] == "idle" and "options_at" not in after


def test_a_cart_whose_summary_missed_its_items_still_keeps_the_page_from_asking_over_it(runs):
    """Review, Dec 9: the state read idle with no total and no items, so opening the page asked Devin for the list
    over the cart ("Updating your order…") and the DoorDash cart kept its items."""
    held = runs["cart_without_items"]
    assert held["offer"]["cart_pending"] is False
    shown = held["shown"]
    assert shown["total"] is None and shown["items_count"] == 0 and shown["cart_pending"] is True
    assert held["plan"] == "as_is" and held["confirms"] == []


def test_a_pickup_stays_a_pickup_while_it_is_placed(runs):
    placed = runs["restated_while_placing"]
    assert placed["confirms"] == ["18.40"]
    assert placed["placing"]["fulfillment"] == "pickup" and placed["placing"]["pickup_from"] == "12 Elm St, Example City"
    assert placed["spoken"][-1] == "Ordered for pickup from Brass Spit Rotisserie. Ready in 15 min."
