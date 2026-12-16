"""The lab launcher's pure pieces (devindash_lab.py). Nothing here patches the modules: install() runs only in the
launcher process, in ./run.sh e2e-food and in test_devindash_lab_relay.py's child process, so this test process
keeps the code as it is."""
import copy
import json
from pathlib import Path

import pytest

from devindash_lab import (CART_ASK, REORDER_RULE, LabTurns, after_words, cart_words, chosen_option, flatten_turns,
                           fulfillment, items_line, lab_framing_text, lab_spec, match_offer, methods_in, placed_words,
                           refusal, reorder_of, saved_offer, strip_lab_lines)
from food_options import (FRESH_SECONDS, LIST_WORDS, NO_METHOD, NO_METHOD_LINE, NO_PICKUP_PLACE, NOT_THE_SAME,
                          REFUSED, WRONG_METHOD, DoorDashMemory, Menu, PastOrder, saved_choice)

REPO = Path(__file__).resolve().parents[2]
SALAD = PastOrder("Copper Spit Rotisserie", "Chicken salad, no cheese, extra onions", "$16.40", "Nov 21")
PHO = PastOrder("Pho Lantern", "Chicken pho, no cilantro, extra lime", "$15.75", None)
CART = ("Copper Spit Rotisserie cart: 1x chicken salad.\nITEMS: 1x Chicken salad (no cheese, extra onions)\n"
        "REORDER OF: Copper Spit Rotisserie · Nov 21\nDELIVER TO: Home\nFINAL TOTAL: $19.85")


def test_framing_says_reorder_only_and_asks_for_the_cart_lines():
    from transport import framing  # his, unpatched
    text = lab_framing_text(framing(True))
    assert "before asking to place the order. " + REORDER_RULE + ". Whenever you present a cart" in text
    assert text.index("ITEMS:") < text.index("REORDER OF:") < text.index("PICKUP FROM:") < text.index("DELIVER TO:") \
        < text.index("On the last line")
    # Each past order says how DoorDash fulfilled it; the cart is what the words asked for, never switched.
    assert "$<price>; <when I last ordered it>; <PICKUP or DELIVERY> | 2)" in text
    assert "never switch it yourself" in text
    assert "FINAL TOTAL: $<amount>" in text and "CONFIRM ORDER" in text  # the gates stay as they are
    assert text.endswith("Here is what I want:")
    # The wording moved: the rules still go in, just before the request.
    moved = lab_framing_text("Be brief. Here is what I want:")
    assert moved.endswith(CART_ASK + "Here is what I want:") and "Only ever reorder" in moved


def test_the_protocol_copy_adds_optional_state_fields_and_leaves_his_alone():
    his = json.loads((REPO / "protocol" / "device.json").read_text())
    before = copy.deepcopy(his)
    lab = lab_spec(his)
    assert his == before
    state = lab["server_to_client"]["state"]
    added = ("options", "option_items", "prices", "option_dates", "option_methods", "options_at", "relay_busy",
             "cart_pending", "fulfillment", "pickup_from", "address", "reorder_of", "reorder_ref", "reorder_items",
             "reorder_refused")
    assert all(state[k]["optional"] for k in added) and state["options"]["maxItems"] == 3


def test_the_cart_lines_and_what_you_picked():
    assert fulfillment(CART) == ("delivery", "Home") and reorder_of(CART) == ("Copper Spit Rotisserie", "Nov 21")
    assert reorder_of("REORDER OF: Pho Lantern") == ("Pho Lantern", None)
    assert items_line(CART) == ["1x Chicken salad (no cheese, extra onions)"]
    assert strip_lab_lines("None of your past orders match that.\nNO MATCH") == "None of your past orders match that."
    assert chosen_option("I'll take option 2: Chicken pho") == "2" and chosen_option("i'll take option two") == "2"
    assert match_offer("I'll take option 1: Chicken salad, from Copper Spit Rotisserie.", (SALAD, PHO)) == SALAD
    # The beaver's own words since Dec 4: number and restaurant. A misheard name still picks by number; a wrong
    # restaurant clearly heard picks nothing.
    assert match_offer("Option 2, from Pho Lantern.", (SALAD, PHO)) == PHO
    assert match_offer("Option 2, from a Pho Lanturn.", (SALAD, PHO)) == PHO
    assert match_offer("Option 2, from Copper Spit Rotisserie.", (SALAD, PHO)) is None
    assert match_offer("the pho lantern one please", (SALAD, PHO)) == PHO
    assert match_offer("something else", (SALAD, PHO)) is None and match_offer("option 1", None) is None


def test_only_a_reorder_of_what_you_picked_gets_through():
    def why(cart, chosen=SALAD):
        return refusal(cart, chosen, "delivery")  # the method is right in all of these: CART is a delivery

    assert why(CART) is None
    assert why(CART.replace("1x Chicken salad (no cheese", "Chicken salad, (no cheese")) is None  # punctuation
    assert why(CART, None) == REFUSED  # you picked nothing: a cart from nowhere
    assert why(CART.replace("REORDER OF: Copper Spit Rotisserie · Nov 21\n", "")) == REFUSED  # no line
    assert why(CART, PHO) == REFUSED  # another restaurant than the one you touched
    assert why(CART.replace("Nov 21", "Oct 3")) == REFUSED  # another past order of the same place
    assert why(CART.replace("1x Chicken", "2x Chicken")) == NOT_THE_SAME  # quantity changed
    assert why(CART.replace("no cheese, ", "")) == NOT_THE_SAME  # a customization dropped
    # No ITEMS line: nobody compared the items, so no "Same as" and no Order (round-2 user test, Dec 3).
    assert why(CART.replace("ITEMS: 1x Chicken salad (no cheese, extra onions)\n", "")) == NOT_THE_SAME
    # A second line of a kind, even blank, makes the cart ambiguous (Sol, Dec 9).
    assert why(CART.replace("ITEMS:", "ITEMS:\nITEMS:")) == NOT_THE_SAME
    assert why(CART.replace("REORDER OF:", "REORDER OF:\nREORDER OF:")) == REFUSED


def test_a_past_order_with_two_items_matches_its_cart():
    """Live, Dec 4: OPTIONS lists items with ", " and the cart's ITEMS line with "|"; both are two items."""
    from devindash_lab import _item_records, items_line, refusal
    offered = "1x Bean Wrap (Extra Beans, no corn or peppers), 1x The Demo Deli Fries (no salt)"
    cart = ("DoorDash estimates delivery in 18 to 28 minutes.\n"
            "ITEMS: 1x Bean Wrap (Extra Beans; no corn or peppers) | 1x The Demo Deli Fries (no salt)\n"
            "REORDER OF: The Demo Deli \u00b7 April 12, 2000\nDELIVER TO: Home\nFINAL TOTAL: $31.40")
    assert _item_records(offered) == _item_records(items_line(cart))
    bite = PastOrder("The Demo Deli", offered, "$24.10", "Apr 12")
    assert refusal(cart, bite, "delivery") is None  # the same order: Order is offered
    assert refusal(cart.replace("(no salt)", "(extra salt)"), bite, "delivery") is not None  # a changed item is not


def test_a_changed_customization_is_not_the_same_order():
    """Codex, Dec 4: sorted words let "no onions, extra cheese" pass for "extra onions, no cheese"."""
    from devindash_lab import _item_records
    assert _item_records("1x Salad (no onions, extra cheese)") != _item_records("1x Salad (extra onions, no cheese)")
    assert _item_records("1x Salad (no onions, extra cheese)") == _item_records(["1x Salad; extra cheese; no onions"])


PICKUP_CART = CART.replace("DELIVER TO: Home", "PICKUP FROM: Copper Spit Rotisserie · 410 Elm St, Example City")


def test_only_the_last_carts_lines_count():
    """Dec 9: one reply held two carts; the second had no lines of its own and took the first one's, so it was shown
    with an Order button."""
    later = "Updated cart: I added a lemonade.\nFINAL TOTAL: $22.85"
    assert refusal(CART + "\n" + later, SALAD, "delivery") == REFUSED
    # The second cart has its own ITEMS and REORDER OF but no DELIVER TO: the first one's does not stand in.
    without_its_line = CART.replace("DELIVER TO: Home\n", "").replace("$19.85", "$22.85")
    assert refusal(CART + "\n" + without_its_line, SALAD, "delivery") == NO_METHOD_LINE
    assert refusal(CART + "\n" + CART, SALAD, "delivery") is None  # the same whole cart twice: the last one counts
    # Prose after the last total is never read; a cart line there never stands in for a missing one.
    assert refusal(CART + "\nActually I switched it to pickup.", SALAD, "delivery") is None
    assert fulfillment(CART.replace("DELIVER TO: Home\n", "") + "\nDELIVER TO: Home") is None


def test_a_cart_line_after_the_total_refuses_the_cart():
    """Review, Dec 9: a pickup cart's total, then "so I set it to delivery:" and a DELIVER TO line, reached Order: the
    lines after the total were not counted. Devin changed the cart after its total, so it is refused."""
    switched = PICKUP_CART + "\nPickup was unavailable, so I set it up as delivery:\nDELIVER TO: Home"
    assert refusal(switched, SALAD, "pickup") == NO_METHOD_LINE and fulfillment(switched) is None
    added = CART + "\nI added your usual lemonade:\nITEMS: 1x Chicken salad (no cheese, extra onions) | 1x Lemonade"
    assert refusal(added, SALAD, "delivery") == NOT_THE_SAME
    assert refusal(CART + "\nREORDER OF: Copper Spit Rotisserie · Oct 3", SALAD, "delivery") == REFUSED


def test_the_cart_checked_is_the_one_whose_total_the_relay_verified():
    """Review, Dec 9: the relay verifies only a "FINAL TOTAL: $d.dd" line (llm). A looser total line after it ("FINAL
    TOTAL: 18.40") ended the lab's cart on a pickup cart while the relay verified the delivery cart's $24.10 before it.
    Both now read the same cart, and the pickup cart's lines after its total refuse it."""
    from llm import stated_final_total
    two = CART + "\nFor pickup instead:\n" + PICKUP_CART.replace("FINAL TOTAL: $19.85", "FINAL TOTAL: 18.40")
    assert str(stated_final_total(two)) == "19.85"  # the relay's total: the delivery cart's
    assert refusal(two, SALAD, "pickup") == REFUSED and refusal(two, SALAD, "delivery") == REFUSED
    assert fulfillment(two) is None


@pytest.mark.parametrize("cart, method, why", [
    (CART, "delivery", None),
    (PICKUP_CART, "pickup", None),
    (CART, "pickup", WRONG_METHOD.format(cart="delivery", chosen="pickup")),
    (PICKUP_CART, "delivery", WRONG_METHOD.format(cart="pickup", chosen="delivery")),
    (CART, None, NO_METHOD),  # your words named neither
    (CART.replace("DELIVER TO: Home\n", ""), "delivery", NO_METHOD_LINE),
    (CART.replace("DELIVER TO: Home", "DELIVER TO: Home\nPICKUP FROM: Copper Spit · 410 Elm St"), "delivery",
     NO_METHOD_LINE),  # both kinds
    (CART.replace("DELIVER TO: Home", "DELIVER TO: Home\nDELIVER TO:"), "delivery", NO_METHOD_LINE),  # a blank second
    (CART.replace("DELIVER TO: Home", "DELIVER TO: Home\nDELIVER TO: " + "Work " * 30), "delivery",
     NO_METHOD_LINE),  # an overlong second
    (CART.replace("DELIVER TO: Home", "DELIVER TO: " + "Work " * 30), "delivery", NO_METHOD_LINE),  # too long to read
    (PICKUP_CART.replace(" · 410 Elm St, Example City", ""), "pickup", NO_PICKUP_PLACE),  # no street
    (PICKUP_CART.replace("410 Elm St, Example City", ""), "pickup", NO_PICKUP_PLACE),  # nothing after the restaurant
    (PICKUP_CART.replace("410 Elm St, Example City", "Example City, XX 00001"), "pickup", NO_PICKUP_PLACE),
    (PICKUP_CART.replace("410 Elm St", "410-B Elm St"), "pickup", None),  # a unit letter is still a street (Sol)
    (CART.replace("Home", "Work - 500 Example St., Suite 4 (front desk), Example City"), "delivery", None),
    (PICKUP_CART.replace("FINAL", "No delivery fee, ready in 15 min.\nFINAL"), "pickup", None),  # prose is not read
])
def test_a_cart_must_state_the_chosen_method(cart, method, why):
    assert refusal(cart, SALAD, method) == why


def test_the_place_shown_is_the_cart_lines_own():
    assert fulfillment(PICKUP_CART) == ("pickup", "410 Elm St, Example City")
    label = "Work - 500 Example St., Suite 4 (front desk), Example City"
    assert fulfillment(CART.replace("Home", label)) == ("delivery", label)  # the whole label, punctuation kept
    assert fulfillment(PICKUP_CART.replace("Copper Spit Rotisserie · ", "")) == ("pickup", "410 Elm St, Example City")


def test_a_store_named_with_its_street_may_give_only_the_city_after_it():
    """Review, Dec 9: REORDER_RULE names a restaurant with several stores with its street, "Demo Roast (101 Sample St)",
    and Devin may then give only the city after it. That pickup names a store you can walk to; a city alone does not."""
    sample = PastOrder("Demo Roast (101 Sample St)", "Half chicken, garlic sauce", "$18.00", "Nov 21")
    cart = ("ITEMS: 1x Half chicken (garlic sauce)\nREORDER OF: Demo Roast (101 Sample St) · Nov 21\n"
            "PICKUP FROM: Demo Roast (101 Sample St) · Example City, XX 00002\nFINAL TOTAL: $18.40")
    assert fulfillment(cart) == ("pickup", "Demo Roast (101 Sample St) · Example City, XX 00002")
    assert refusal(cart, sample, "pickup") is None
    assert refusal(cart.replace("Example City, XX 00002", "101 Sample St, Example City"), sample, "pickup") is None
    studio = PastOrder("Studio 54 Grill", "Half chicken, garlic sauce", "$18.00", "Nov 21")
    city_only = cart.replace("Demo Roast (101 Sample St)", "Studio 54 Grill")
    assert refusal(city_only, studio, "pickup") == NO_PICKUP_PLACE  # a number in a name is no street


def test_your_words_name_pickup_or_delivery_and_restaurant_names_do_not():
    delivery_co = PastOrder("Delivery Co", "Burrito bowl, no beans", "$12.10", "Nov 2")
    assert methods_in("Option 1, from Delivery Co, for pickup.", (delivery_co, SALAD)) == {"pickup"}
    assert methods_in("option one from delivery co for pick-up", (delivery_co,)) == {"pickup"}
    assert methods_in("Make it delivery instead.") == {"delivery"}
    assert methods_in("pickup, not delivery") == {"pickup", "delivery"}
    assert methods_in("Option 2, from Pho Lantern.", (SALAD, PHO)) == set()
    # A pick from the saved list names the order's items too (saved_choice); a method word in them is no method.
    special = PastOrder("Brass Spit Rotisserie", "1x Delivery Special combo (no onions)", "$18.40", "Nov 21")
    words = saved_choice(Menu("Which one?", (special,)), 0, "pickup")
    assert "Delivery Special" in words and methods_in(words, (special,)) == {"pickup"}
    assert after_words(words, (special,), None, None) == (special, "pickup")


def test_a_new_pick_never_inherits_the_last_picks_method():
    offered = (SALAD, PHO)
    picked = after_words("Option 1, from Copper Spit Rotisserie, for pickup.", offered, None, None)
    assert picked == (SALAD, "pickup")
    assert after_words("Option 2, from Pho Lantern.", offered, *picked) == (PHO, None)  # its own words named none
    assert after_words("Add a lemonade.", offered, *picked) == picked  # a change to the order keeps it
    assert after_words("Make it delivery instead.", offered, *picked) == (SALAD, "delivery")
    assert after_words("Pickup or delivery, whichever is faster.", offered, *picked) == (SALAD, None)
    # Asking for the list again ends the pick (Sol 7b): the list Devin sends back is an offer, not a late repeat.
    assert after_words(LIST_WORDS, offered, *picked) == (None, None)
    assert after_words("show me my past orders", offered, *picked) == (None, None)


def test_the_saved_list_is_the_offer_again_whenever_it_lists_something(tmp_path):
    log, now = str(tmp_path / "orders.jsonl"), 1_765_300_000
    memory = DoorDashMemory(tmp_path / "doordash.json")  # next to ORDERS_LOG, as watch_serve puts both in the run folder
    assert saved_offer(log, now) is None and saved_offer(None, now) is None
    memory.orders(Menu("Which one?", (SALAD, PHO)), now - 600)
    assert saved_offer(log, now) == ((SALAD, PHO), now - 600)
    # A card the beaver put up just before the 3-hour mark is picked from a little after it (review, Dec 9).
    assert saved_offer(log, now - 600 + FRESH_SECONDS + 45) == ((SALAD, PHO), now - 600)
    # Dec 15: a stale list opens at once with Refresh beside it, so a pick from it is still put back, at any age.
    assert saved_offer(log, now + 30 * 86400) == ((SALAD, PHO), now - 600)
    memory.empty(now)
    assert saved_offer(log, now) is None  # Devin found none: nothing to pick from


def test_the_cart_line_says_pickup_and_ready_in():
    """What the beaver says when it presents a cart and after it places it, in order.py's words, with the method."""
    said = "One Chicken salad from Copper Spit Rotisserie, $19.85 total, arriving in 15 min. Hold the button to order."
    assert cart_words(said, ("pickup", "410 Elm St, Example City")) == (
        "One Chicken salad from Copper Spit Rotisserie, $19.85 total, ready in 15 min. Pickup at 410 Elm St, "
        "Example City. Hold the button to order.")
    assert cart_words(said, ("delivery", "Home")) == (
        "One Chicken salad from Copper Spit Rotisserie, $19.85 total, arriving in 15 min. Delivery to Home. Hold the "
        "button to order.")
    placed = placed_words("Ordered from Copper Spit Rotisserie. Arriving in 15 min.")
    assert placed == "Ordered for pickup from Copper Spit Rotisserie. Ready in 15 min."
    assert placed_words(placed) == placed  # said again (a repeat): the same words


def test_a_replay_can_branch_on_your_words_and_on_the_option_you_chose():
    turns = [{"by_words": [{"when": r"\breorder\b", "turn": ["offer"]}], "otherwise": {"restart": True, "turn": ["no match"]}},
             {"by_option": {"1": ["salad cart"], "2": ["pho cart"]}, "names": {"pho": "2"}, "default": "1"},
             ["discard"]]
    assert flatten_turns(turns) == [["offer"], ["no match"], ["salad cart"], ["pho cart"], ["discard"]]
    sent: list[str] = []
    replay = LabTurns(turns, loop=True, sent=sent)
    sent.append("framing...\n\nGet me a pizza")
    assert next(replay) == ["no match"]
    sent.append("framing...\n\nReorder my usual lunch")
    assert next(replay) == ["offer"]  # started over after the refusal
    sent.append("I'll take option 2: Chicken pho, from Pho Lantern.")
    assert next(replay) == ["pho cart"]
    assert next(replay) == ["discard"]
    sent.append("Reorder my lunch")
    assert next(replay) == ["offer"]  # loops, like the replay server
    sent.append("whatever you think")
    assert next(replay) == ["salad cart"]  # the default
    assert next(LabTurns([], loop=False, sent=[]), None) is None
