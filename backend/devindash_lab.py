"""The DevinDash server, run from the repo with the lab's additions patched in memory. The files are never written.

    python devindash_lab.py <repo backend folder> [--replay FIXTURE]

Product rule (Dec 3): on the device DevinDash is REORDER ONLY, enforced. The lab starts the server this way for
replay and live (watch_serve.start_devindash). In this process only, it:
  1. framing(): Devin may only reorder. It offers up to three matching past orders on one `OPTIONS:` line (restaurant;
     items with their exact customizations; price; last time; PICKUP or DELIVERY), never builds a cart from scratch or
     changes an item, answers `NO MATCH` when nothing in your history fits, and puts ITEMS, REORDER OF and one PICKUP
     FROM or DELIVER TO line on a cart.
  2. the relay (order.OrderRelay): reads those lines the way it reads FINAL TOTAL, before the summary (OPTIONS and
     NO MATCH are never spoken). Past orders go to the device as state.options / option_items / prices /
     option_dates / option_methods; what you picked, and pickup or delivery, are remembered from the words Devin
     actually got ("option 2, for pickup", or the restaurant's name). A pick from the list the lab saved
     ("option 2 of my recent orders: ...") puts that list back as the offer once the relay no longer holds it.
  3. enforcement: only the last cart in Devin's reply counts, ending on the total line the relay verified. It is
     presented (the only way to its Order button, and so to CONFIRM ORDER) only when it has each of its lines once
     (none after its total), its REORDER OF line matches the past order you
     picked, its ITEMS line has the same items and customizations as that past order, and its PICKUP FROM or DELIVER
     TO line is the one your words named (a pickup with the store's street). Otherwise the relay speaks a refusal
     instead (state.reorder_refused) and never arms the hold: no Order button, only Cancel. NO MATCH is refused the
     same way, with nothing to cancel. The one place an order is sent (_confirm) checks all this again. The gates
     (FINAL TOTAL, the hold, CONFIRM ORDER, the dry run, the price cap) are untouched and still apply.
  4. the protocol check: the server validates every frame against protocol/device.json; it now validates against a lab
     copy built in memory from the file, plus the lab's optional state fields.
  5. replay fixtures: a turn may branch on what you said ("by_words") or on the option you chose ("by_option"), so a
     demo follows your touch. The FixtureSummarizer sees every branch as a turn of its own.
  6. listens on 127.0.0.1 only, and exits with the lab (what devindash_runner.py did).
Every patch wraps the function and calls it; none copies the logic. If a name it patches disappears, install() fails
loudly at start (no silent half-patched server). See check_hooks().
"""
from __future__ import annotations

import contextvars
import copy
import importlib.util
import logging
import os
import re
import sys
import threading
import time
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True  # nothing written in the repo, not even __pycache__
LAB_BACKEND = Path(__file__).resolve().parent
if str(LAB_BACKEND) not in sys.path:
    sys.path.append(str(LAB_BACKEND))
import llm  # noqa: E402
from food_options import (LIST_REQUEST, NO_METHOD, NO_METHOD_LINE, NO_PICKUP_PLACE, NOT_THE_SAME,  # noqa: E402
                          REFUSED, SAVED_FILE, SAVED_PICK, WRONG_METHOD, DoorDashMemory, PastOrder,
                          past_orders_line, strip_options_lines)

log = logging.getLogger("beaver.devindash_lab")

REORDER_RULE = (
    "Only ever reorder: when I ask for food, look only at my past DoorDash orders and offer up to three recent past "
    "orders that match what I said, newest first, ending that message with one line exactly like "
    "OPTIONS: 1) <restaurant>; <items with their exact customizations>; $<price>; <when I last ordered it>; "
    "<PICKUP or DELIVERY> | 2) ... with no other text on that line (only the date and the PICKUP or DELIVERY field "
    "may be left out, when you do not know them). The PICKUP or DELIVERY field is how DoorDash fulfilled that past "
    "order, read from DoorDash's own record of it, never guessed from an address or a price. List each past order "
    "once: when I ordered the same items from the same restaurant more than once, list only the newest. When a "
    "restaurant has more than one store, put the street in the restaurant field, for example Example Grill "
    "(12 Main St), and use exactly that text everywhere after. Never build a cart from scratch and never add, remove "
    "or change an item or a customization: a reorder has exactly the items and customizations of the past order I "
    "picked. A reorder is pickup or delivery as my message says (for pickup, or for delivery): set the cart to that "
    "before you show it, and never switch it yourself. If nothing in my past orders matches what I asked for, say so "
    "in one short sentence, write NO MATCH on the next line, and stop"
)
REORDER_ASK = REORDER_RULE + ". "  # its own sentence, right after the first one
CART_ASK = (
    "Just before the FINAL TOTAL line of every cart message, write these three lines, each with no other text: "
    "ITEMS: <quantity>x <item with its customizations> | <quantity>x <next item>, then "
    "REORDER OF: <the restaurant exactly as on the OPTIONS line> · <the date or order reference of the past order>, "
    "then exactly one of PICKUP FROM: <restaurant> · <the store's street address> or "
    "DELIVER TO: <the saved address label, for example Home>, for the pickup or delivery that DoorDash's order "
    "preview shows for this cart. For a pickup, give the time it will be ready instead of a delivery estimate; a "
    "pickup has no Dasher tip. If the pickup or delivery I asked for is not possible for this order, do not switch to "
    "the other one and do not show a cart or a FINAL TOTAL: say why in one short sentence and stop. After CONFIRM "
    "ORDER, place it with the same pickup or delivery and the same store. "
)
_RULE_ANCHOR = "before asking to place the order. "
_CART_ANCHOR = "give the delivery estimate. "
_REQUEST_ANCHOR = "Here is what I want:"
_DELIVER_LINE = re.compile(r"^[ \t]*DELIVER TO:[ \t]*(\S.{0,119}?)[ \t]*$", re.M | re.I)
_PICKUP_LINE = re.compile(r"^[ \t]*PICKUP FROM:[ \t]*(\S.{0,119}?)[ \t]*$", re.M | re.I)
_FINAL_TOTAL = re.compile(r"^[ \t]*FINAL TOTAL:[ \t]*\$?\s*\d", re.M | re.I)  # the cart's last line (framing)
# Where one cart ends: only the total line the relay verifies a total from, so the cart checked here is the one whose
# total the relay took (review, Dec 9: a "FINAL TOTAL: 18.40" with no $ ended the lab's cart on a pickup cart while the
# relay verified the delivery cart's $24.10 before it). Read at import: a rename fails the launcher at start.
_RELAY_TOTAL = llm._FINAL_TOTAL
_REORDER_LINE = re.compile(r"^[ \t]*REORDER OF:[ \t]*(\S.{0,119}?)[ \t]*$", re.M | re.I)
_ITEMS_LINE = re.compile(r"^[ \t]*ITEMS:[ \t]*(\S.{0,399}?)[ \t]*$", re.M | re.I)
# The cart lines counted with no value read: a blank or overlong second line is invisible to the readers above but
# still makes the cart ambiguous (Sol, Dec 9).
_CART_HEADER = re.compile(r"^\s*(ITEMS|REORDER OF|PICKUP FROM|DELIVER TO):", re.M | re.I)
_SEPARATOR = re.compile(r"\s*(?:·|\s-\s|\s–\s|\s—\s|\|)\s*")
_STREET_NUMBER = re.compile(r"\b\d+(?:-?[a-z])?\s+[a-z0-9]", re.I)  # "12 Elm St", "12-A Elm St"; not "XX 00003"
_IN_PARENS = re.compile(r"\(([^)]*)\)")
_PICKUP_WORD = re.compile(r"\bpick ?up\b")
_DELIVERY_WORD = re.compile(r"\bdeliver(?:y|ed)?\b")
_HOLD_WORDS = " Hold the button to order."  # how order.py's presented cart ends
_NO_MATCH_LINE = re.compile(r"^[ \t]*NO MATCH\.?[ \t]*$", re.M | re.I)
_OPTION_WORDS = {"one": "1", "two": "2", "three": "3", "first": "1", "second": "2", "third": "3"}
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_FILLER = {"with", "and", "w", "the", "a", "an", "of", "x", "1", "1x", "x1", "one", "plus"}

# What the current reply group says, for the relay's own state changes in that same task (not the progress watcher's
# or a timer's, which run in other tasks and see the defaults).
_OFFER: contextvars.ContextVar = contextvars.ContextVar("lab_offer", default=None)
_CART: contextvars.ContextVar = contextvars.ContextVar("lab_cart", default=None)
_REFUSING: contextvars.ContextVar = contextvars.ContextVar("lab_refusing", default=None)


# ---- 1. framing

def lab_framing_text(text: str) -> str:
    """The framing text with the reorder-only rule and the cart lines put in. Where the wording moved, they go just
    before "Here is what I want:" (the text must end with it: your words follow)."""
    missing = []
    if _RULE_ANCHOR in text:
        text = text.replace(_RULE_ANCHOR, _RULE_ANCHOR + REORDER_ASK, 1)
    else:
        missing.append(REORDER_ASK)
    if _CART_ANCHOR in text:
        text = text.replace(_CART_ANCHOR, _CART_ANCHOR + CART_ASK, 1)
    else:
        missing.append(CART_ASK)
    if missing:
        log.warning("framing() wording changed: the lab's rules go before the request instead")
        extra = "".join(missing)
        text = text.replace(_REQUEST_ANCHOR, extra + _REQUEST_ANCHOR, 1) if _REQUEST_ANCHOR in text else text + " " + extra
    return text


def lab_framing(original):
    def framing(dry_run: bool) -> str:
        return lab_framing_text(original(dry_run))
    framing.__wrapped__ = original
    return framing


# ---- 2. reading Devin's lines

def strip_lab_lines(text: str) -> str:
    """Devin's text without the lines that are for the lab only (OPTIONS, NO MATCH): what gets summarized and spoken."""
    return "\n".join(line for line in strip_options_lines(text).split("\n") if not _NO_MATCH_LINE.fullmatch(line))


def _last_cart(text: str) -> tuple[int, int]:
    """Where the last cart is in Devin's text: from just after the relay's total line before it (or the start)
    through its own. No total line: the whole text."""
    ends = [match.end() for match in _RELAY_TOTAL.finditer(text)]
    if not ends:
        return 0, len(text)
    return (ends[-2] if len(ends) > 1 else 0), ends[-1]


def cart_block(text: str) -> str:
    """The last cart in Devin's text, through its FINAL TOTAL line. A cart's lines come before its total (framing), so
    an earlier cart's lines never count for it (Dec 9: a later cart without lines inherited an earlier cart's)."""
    text = text or ""
    start, end = _last_cart(text)
    return text[start:end]


def _headers(text: str) -> Counter:
    """How many of each cart line the last cart has, with no value read, a line written after its total included.
    Such a line never stands in for a missing one (its value is not read), but it means the cart changed after its
    total, so the cart is ambiguous (review, Dec 9: a pickup cart's total, then "so I set it to delivery:" and a
    DELIVER TO line, reached Order)."""
    text = text or ""
    return Counter(header.upper() for header in _CART_HEADER.findall(text, _last_cart(text)[0]))


def fulfillment(cart_text: str) -> tuple[str, str] | None:
    """("pickup", the store's place) or ("delivery", the address label) from the last cart's one PICKUP FROM or
    DELIVER TO line; None when that cart has none, or more than one of either kind (one after its total counts).
    Prose is never read: "no delivery fee" or "switched it to delivery" changes nothing (the framing itself asks for a
    "delivery estimate")."""
    block = cart_block(cart_text)
    heads = _headers(cart_text)
    if heads["PICKUP FROM"] + heads["DELIVER TO"] != 1:
        return None
    pickup, deliver = _PICKUP_LINE.findall(block), _DELIVER_LINE.findall(block)
    if pickup:
        # "Brass Spit Rotisserie · 12 Elm St, Example City": the place is what follows the restaurant.
        whole = pickup[0].strip()
        parts = _SEPARATOR.split(whole, maxsplit=1)
        place = parts[-1].strip()
        if not _STREET_NUMBER.search(place) and any(_STREET_NUMBER.search(s) for s in _IN_PARENS.findall(parts[0])):
            # "Demo Roast (101 Sample St) · Example City": a restaurant with more than one store is named with its
            # street (REORDER_RULE), so Devin may give only the city after it (review, Dec 9).
            place = whole
        return "pickup", place
    if deliver:
        return "delivery", deliver[0].strip()  # the whole label, punctuation kept
    return None  # its one line is blank or too long


def reorder_of(text: str) -> tuple[str, str | None] | None:
    """(restaurant, date or order reference) from the last `REORDER OF: Copper Spit Rotisserie · Nov 21` line."""
    lines = _REORDER_LINE.findall(text or "")
    if not lines:
        return None
    parts = _SEPARATOR.split(lines[-1], maxsplit=1)
    restaurant = parts[0].strip()
    ref = parts[1].strip() if len(parts) > 1 else ""
    return (restaurant, ref or None) if restaurant else None


def items_line(text: str) -> list[str] | None:
    lines = _ITEMS_LINE.findall(text or "")
    return [item.strip() for item in lines[-1].split("|") if item.strip()] if lines else None


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").casefold()))


def _same_place(a: str, b: str) -> bool:
    """The same restaurant, word for word (Codex review, Dec 3: "Pho" matched "Pho Palace")."""
    a, b = _plain(a), _plain(b)
    return bool(a and b) and a == b


def _day(text: str) -> tuple[str, int] | None:
    match = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b", (text or "").casefold())
    return (match[1], int(match[2])) if match else None


def _same_past_order(ref: str | None, last: str | None) -> bool:
    """The cart's date or reference against the date the option showed (when both are known)."""
    if not ref or not last:
        return True
    a, b = _day(ref), _day(last)
    return a == b if a and b else _same_place(ref, last)


def _item_records(items: list[str] | str) -> list[str]:
    """Each item on its own, with its quantity and its customizations (Codex review, Dec 3: one bag of words let
    "2x Burger, 1x Fries" equal "1x Burger | 2x Fries", and a "no cheese" move from one item to another)."""
    # A cart's ITEMS line splits items with "|"; Devin's OPTIONS line with ", " before the next quantity ("..., 1x The
    # Demo Deli Fries"). Read both ways, or every past order with two items is "not the same" (live, Dec 4).
    parts = items if isinstance(items, list) else re.split(r"\s*\|\s*|,\s*(?=\d+\s*[x\u00d7]\s)", items or "")
    out = []
    for part in parts:
        # Each phrase keeps its word order (Codex, Dec 4: sorted words let "no onions, extra cheese" equal "extra
        # onions, no cheese"); the phrases may come in any order ("Wrap (no cheese, extra rice)" = "Wrap; extra
        # rice; no cheese"). A quantity of one is the default (_FILLER); "2x" keeps its "2".
        phrases = []
        for phrase in re.split(r"[(),;]+", part):
            words = [w[:-1] if re.fullmatch(r"\d+x", w) else w for w in re.findall(r"[a-z0-9]+", phrase.casefold())]
            words = [w for w in words if w not in _FILLER]
            if words:
                phrases.append(" ".join(words))
        if phrases:
            out.append(" / ".join(sorted(phrases)))
    return sorted(out)


def method_refusal(method: str | None, cart: tuple[str, str] | None) -> str | None:
    """None when a cart's pickup or delivery (fulfillment()) is the one your words named; else why not."""
    if method is None:
        return NO_METHOD
    if cart is None:
        return NO_METHOD_LINE
    if cart[0] != method:
        return WRONG_METHOD.format(cart=cart[0], chosen=method)
    if method == "pickup" and not _STREET_NUMBER.search(cart[1]):
        return NO_PICKUP_PLACE  # "PICKUP FROM: Demo Roast" names no store you could walk to (Sol, Dec 9)
    return None


def refusal(cart_text: str, chosen: PastOrder | None, method: str | None) -> str | None:
    """None when the last cart in the text is a reorder of the past order you picked, for the pickup or delivery your
    words named; else the words to show instead of Order."""
    block = cart_block(cart_text)
    heads = _headers(cart_text)
    of = reorder_of(block)
    if chosen is None or heads["REORDER OF"] != 1 or of is None or not _same_place(of[0], chosen.restaurant) \
            or not _same_past_order(of[1], chosen.last):
        return REFUSED
    listed = items_line(block)
    # No ITEMS line means nobody compared the items: never "Same as" on trust (round-2 user test, Dec 3).
    if heads["ITEMS"] != 1 or listed is None or _item_records(listed) != _item_records(chosen.items):
        return NOT_THE_SAME
    return method_refusal(method, fulfillment(cart_text))


def methods_in(text: str, offered: tuple[PastOrder, ...] | None = None) -> set[str]:
    """The methods your words name ("pickup", "delivery"), read after the offered orders' restaurants and items are
    taken out: "Option 1, from Delivery Co, for pickup." names only pickup, and so does a pick from the saved list
    that names a "Delivery Special combo" (Sol, Dec 9)."""
    plain = f" {_plain(text)} "
    for order in offered or ():
        for name in (_plain(order.restaurant), _plain(order.items)):
            if name:
                plain = plain.replace(f" {name} ", " ")
    return {method for method, word in (("pickup", _PICKUP_WORD), ("delivery", _DELIVERY_WORD)) if word.search(plain)}


def after_words(text: str, offered: tuple[PastOrder, ...] | None, chosen: PastOrder | None,
                method: str | None) -> tuple[PastOrder | None, str | None]:
    """(the past order picked, pickup or delivery) once these words reach Devin. A pick takes only the method its own
    words name, never the last pick's; words that name one method and no pick ("make it delivery") change it; words
    that name both leave none. Asking for the list again ends the pick: the list that comes back is a new offer, not a
    late repeat to ignore (Sol, Dec 9: the relay sat on "thinking" until it lost Devin)."""
    if LIST_REQUEST.search(text or ""):
        return None, None
    picked = match_offer(text, offered)
    named = methods_in(text, offered)
    if picked is not None or named:
        method = next(iter(named)) if len(named) == 1 else None
    return picked or chosen, method


def saved_offer(orders_log: str | None, now: float) -> tuple[tuple[PastOrder, ...], int] | None:
    """The list the lab saved (food_options.DoorDashMemory, in the run folder next to ORDERS_LOG) and when Devin sent
    it, while it lists something. Any age (Dec 15): the page now opens a stale list at once and offers Refresh, so a
    pick from it must still be checked against the order its words name. The cart check, the price shown before Order
    and MAX_ORDER_TOTAL still apply."""
    if not orders_log:
        return None
    saved = DoorDashMemory(Path(orders_log).with_name(SAVED_FILE)).saved()
    return saved if saved and saved[0] else None


def cart_words(text: str, cart: tuple[str, str]) -> str:
    """The presented cart's words with its pickup or delivery said. order.py's "..., $18.40 total, arriving in 15 min.
    Hold the button to order." becomes "..., ready in 15 min. Pickup at 12 Elm St. Hold..." for a pickup, and gains
    "Delivery to Home." for a delivery."""
    kind, place = cart
    if kind == "pickup":
        text = text.replace(", arriving in ", ", ready in ")
        said = f" Pickup at {place.rstrip('.')}."
    else:
        said = f" Delivery to {place.rstrip('.')}."
    return text.replace(_HOLD_WORDS, said + _HOLD_WORDS, 1) if _HOLD_WORDS in text else text + said


def placed_words(text: str) -> str:
    """order.py's "Ordered from X. Arriving in 20 min." for a pickup: "Ordered for pickup from X. Ready in 20 min."
    Saying it again (a repeat) changes nothing more."""
    return re.sub(r"^Ordered(?= from |\.)", "Ordered for pickup", text).replace(" Arriving in ", " Ready in ")


def chosen_option(text: str, names: dict[str, str] | None = None) -> str | None:
    """The option number in what DevinDash was told ("I'll take option 2: ..."), or by a name."""
    match = re.search(r"\boption\s+(\d|one|two|three)\b", text or "", re.I) or \
        re.search(r"\b(first|second|third)\s+one\b", text or "", re.I)
    if match:
        return _OPTION_WORDS.get(match[1].lower(), match[1])
    for word, key in (names or {}).items():
        if word.lower() in (text or "").lower():
            return key
    return None


def match_offer(text: str, offered: tuple[PastOrder, ...] | None) -> PastOrder | None:
    """The past order your words pick: its number, or the one restaurant you named."""
    if not offered:
        return None
    key = chosen_option(text)
    named = [order for order in offered if _plain(order.restaurant) and _plain(order.restaurant) in _plain(text)]
    if key and key.isdigit() and 1 <= int(key) <= len(offered):
        by_number = offered[int(key) - 1]
        # A tap reaches DevinDash as speech: "option two, the Pho Lantern". When the number and the name disagree
        # (a misheard number), nothing is picked (Codex review, Dec 3).
        if named and by_number not in named:
            return None
        return by_number
    return named[0] if len(named) == 1 else None


# ---- 3. the relay

def _why_not(relay) -> str | None:
    """None when the cart on hand is a checked reorder of your pick, for the pickup or delivery your words named;
    else why it has no Order button."""
    if getattr(relay, "_lab_reorder", None) is None:
        return getattr(relay, "_lab_refusal", None) or REFUSED
    # Checked again here, not only when the cart came: the words may have changed the method since.
    return method_refusal(getattr(relay, "_lab_method", None), getattr(relay, "_lab_cart_method", None))


def _patch_relay(order) -> None:
    relay = order.OrderRelay
    group, set_state, payload = relay.handle_group, relay._set_state, relay.state_payload
    show_cart, present_cart, clear_cart, end_order = relay._show_cart, relay._present_cart, relay._clear_cart, relay._end_order
    send_text, confirm, speak, finish_discard = relay._send_user_text, relay._confirm, relay._speak, relay._finish_discard

    async def ask_past_orders(self, offer) -> None:
        """Your past orders as buttons, on the question already shown, or on one we ask ourselves."""
        if self._mood == "idle" and self._caption:
            self._lab_options = offer
            await self.emit(self.state_payload())
            return
        token = _OFFER.set(offer)
        try:
            await self._set_state("idle", "Which one should I order again?")
        finally:
            _OFFER.reset(token)

    async def handle_group(self, devin_text: str, new_text: str | None = None) -> None:
        latest = devin_text if new_text is None else new_text
        offer = past_orders_line(latest)
        if offer and offer == getattr(self, "_lab_offered", None) and getattr(self, "_lab_chosen", None) is not None \
                and not _FINAL_TOTAL.search(latest):
            # The same list again after you picked from it (a late or repeated reply, Dec 4: "Which one should I order
            # again?" came back after the pick): your pick stands, nothing changes on the beaver.
            log.info("the same past orders again after a pick: kept the pick")
            return
        if offer:
            self._lab_offered, self._lab_chosen, self._lab_method = offer, None, None
            self._lab_offered_at = int(time.time())
        stripped = strip_lab_lines(devin_text)
        if offer and not stripped.strip():
            # Only the OPTIONS line, no question before it (the live Devin, Dec 4).
            await ask_past_orders(self, offer)
            return
        tokens = (_OFFER.set(offer), _CART.set(devin_text),
                  _REFUSING.set(REFUSED if _NO_MATCH_LINE.search(latest) else None))
        summarizer, summarize = self.summarizer, None
        had_own = "summarize" in vars(summarizer)
        if _FINAL_TOTAL.search(latest) and not getattr(self, "_live_in_flight", False):
            # A reply with the cart lines is a cart, whatever the summary model calls it (live, Dec 4: "...I didn't
            # place the order" read as a status, and the cart sat on the waiting screen as a step).
            summarize = summarizer.summarize

            async def as_cart(text):
                summary = await summarize(text)
                if summary.kind not in ("cart", "discarded"):
                    summary.kind = "cart"
                return summary

            summarizer.summarize = as_cart
        try:
            await group(self, stripped, None if new_text is None else strip_lab_lines(new_text))
        finally:
            if summarize is not None:
                if had_own:
                    summarizer.summarize = summarize
                else:
                    del summarizer.summarize  # back to the class's own method
            for var, token in zip((_OFFER, _CART, _REFUSING), tokens):
                var.reset(token)
        if offer and self._mood != "idle":
            # Words around the list that read as "still working" ("From your receipts:", Dec 4): the list was dropped
            # and the beaver waited until DevinDash gave up 6 minutes later. Past orders always end the wait.
            await ask_past_orders(self, offer)

    async def _send_user_text(self, text: str, *, caption: str | None = None) -> None:
        # Only words Devin actually gets pick an order or change pickup or delivery: words the relay drops (Devin
        # still working, a checkout phrase) never do (Sol, Dec 9). Its change branch already cleared the cart and hold.
        saved = saved_offer(getattr(self.cfg, "orders_log", None), time.time()) if SAVED_PICK.search(text or "") \
            else None
        if saved:
            # A pick from the lab's saved list once this relay no longer holds it (an order ended, a restart): that list
            # is the offer again, so the cart is checked against the order these words name in full (Dec 9).
            self._lab_offered, self._lab_offered_at = saved
        self._lab_chosen, self._lab_method = after_words(
            text, getattr(self, "_lab_offered", None), getattr(self, "_lab_chosen", None),
            getattr(self, "_lab_method", None))
        await send_text(self, text, caption=caption)

    async def _set_state(self, mood: str, caption: str = "") -> None:
        refusing = _REFUSING.get()
        if refusing and mood == "thinking":
            mood = "idle"  # NO MATCH is an answer, not more work: nothing is coming after it
        offer = _OFFER.get()
        self._lab_options = offer if offer and mood == "idle" else None  # any other state change drops them
        self._lab_refused = refusing if refusing and mood == "idle" else None
        await set_state(self, mood, caption)

    def state_payload(self) -> dict:
        state = payload(self)
        state["relay_busy"] = bool(self.busy)  # words said now are dropped: opening the page must not ask Devin
        # Words said now change the cart, even one whose summary missed its items and total (review, Dec 9: opening the
        # page asked for the list over it): the page leaves it as it is.
        state["cart_pending"] = bool(self.cart_pending)
        offer = getattr(self, "_lab_options", None)
        if offer and state["mood"] == "idle":
            state["options"] = [o.restaurant for o in offer]
            state["option_items"] = [o.items for o in offer]
            state["prices"] = [o.price or "" for o in offer]
            state["option_dates"] = [o.last or "" for o in offer]
            state["option_methods"] = [o.method or "" for o in offer]
        if getattr(self, "_lab_offered_at", None) is not None:
            state["options_at"] = self._lab_offered_at  # the list that can still be picked, until the order ends
        refused = getattr(self, "_lab_refused", None)
        if refused and state["mood"] == "idle":
            state["reorder_refused"] = refused
        if state["total"] is not None and _why_not(self) is None:
            state["reorder_of"], state["reorder_ref"], state["reorder_items"] = self._lab_reorder
            kind, place = self._lab_cart_method
            state["fulfillment"] = kind
            state["pickup_from" if kind == "pickup" else "address"] = place
        return state

    async def _show_cart(self, verified_total, summary, reply_version) -> None:
        if getattr(self, "_live_in_flight", False):
            # Being placed: order.py ignores a restated cart now, so keep the checked cart's pickup or delivery too
            # (a restatement without its PICKUP FROM line made the placed screen read like a delivery, Dec 9).
            await show_cart(self, verified_total, summary, reply_version)
            return
        devin_text = _CART.get() or ""
        cart_text = cart_block(devin_text)
        chosen = getattr(self, "_lab_chosen", None)
        # Only from this cart's own line: never an earlier cart's address (Dec 9). Both read the whole reply, so a cart
        # line after the last total is seen and refused.
        self._lab_cart_method = fulfillment(devin_text)
        self._lab_refusal = refusal(devin_text, chosen, getattr(self, "_lab_method", None))
        if self._lab_refusal is None:
            of = reorder_of(cart_text)
            # What the cart holds, with its customizations (the ITEMS line), else the summary's short item names.
            listed = items_line(cart_text) or [f"{item.quantity}x {item.name}" for item in getattr(summary, "items", [])]
            if len(listed) > 4:
                listed = listed[:3] + [f"+{len(listed) - 3} more"]
            self._lab_reorder = (of[0], of[1] or chosen.last, listed)
        else:
            self._lab_reorder = None
            log.info("cart refused on the device: %s", self._lab_refusal)
        await show_cart(self, verified_total, summary, reply_version)

    async def _present_cart(self, total) -> None:
        reason = _why_not(self)
        if reason:
            # Not a reorder of what you picked, or not your pickup or delivery: never presented, so the hold is never
            # armed and CONFIRM ORDER can never be sent. This covers a new cart, a repeat, the approval timer and
            # poll recovery. You hear and see why, with Cancel.
            token = _REFUSING.set(reason)
            try:
                await self._speak("idle", reason)
            finally:
                _REFUSING.reset(token)
            return
        await present_cart(self, total)

    async def _confirm(self) -> None:
        reason = _why_not(self)
        if reason:
            # The one place an order is sent (dry runs too): a hold armed by any path the lab does not gate still
            # orders nothing here.
            log.warning("hold refused, nothing ordered: %s", reason)
            self._clear_approval()
            return
        await confirm(self)

    async def _speak(self, mood: str, text: str, *, caption: str | None = None, present_cart: bool = False) -> None:
        # The words change before order.py sets them as the caption too: the device checks the two are the same.
        cart = getattr(self, "_lab_cart_method", None)
        if cart and present_cart:
            text = cart_words(text, cart)
        elif cart and cart[0] == "pickup" and mood == "ordered" and caption == "Ordered":
            text = placed_words(text)
        await speak(self, mood, text, caption=caption, present_cart=present_cart)

    def _clear_cart(self) -> None:
        self._lab_cart_method = self._lab_reorder = self._lab_refusal = None
        clear_cart(self)

    def _end_order(self) -> None:
        # Not in _clear_cart: a change to the order ("add a drink") keeps the pickup or delivery you picked.
        self._lab_offered = self._lab_chosen = self._lab_method = self._lab_offered_at = None
        end_order(self)

    async def _finish_discard(self) -> None:
        # order.py says nothing when a discard ends on the empty idle screen (the silent one after a dry run), so the
        # last state still read busy, with a list that was gone: a page opened later waited on it for good (Dec 9).
        quiet = self._next_order is None and self._mood == "idle" and not self._caption
        await finish_discard(self)
        if quiet:
            await self.emit(self.state_payload())

    patches = {"handle_group": handle_group, "_send_user_text": _send_user_text, "_set_state": _set_state,
               "state_payload": state_payload, "_show_cart": _show_cart, "_present_cart": _present_cart,
               "_confirm": _confirm, "_speak": _speak, "_clear_cart": _clear_cart, "_end_order": _end_order,
               "_finish_discard": _finish_discard}
    for name, fn in patches.items():
        fn.__wrapped__ = getattr(relay, name)
        setattr(relay, name, fn)


# ---- 4. the protocol

def lab_spec(spec: dict) -> dict:
    """A copy of the device protocol with the lab's optional state fields. The file is read, never written."""
    lab = copy.deepcopy(spec)
    state = lab["server_to_client"]["state"]

    def strings(most: int, what: str) -> dict:
        return {"type": ["array"], "items": {"type": ["string"]}, "maxItems": most, "optional": True, "description": what}

    def text(what: str) -> dict:
        return {"type": ["string", "null"], "optional": True, "description": what}

    state.update({
        "options": strings(3, "Lab: the restaurants of the past orders Devin offers to reorder."),
        "option_items": strings(3, "Lab: each past order's items with their customizations."),
        "prices": strings(3, "Lab: each past order's price, empty when Devin gave none."),
        "option_dates": strings(3, "Lab: when each past order was last ordered, empty when unknown."),
        "option_methods": strings(3, "Lab: how DoorDash fulfilled each past order (pickup, delivery), empty when unknown."),
        "options_at": {"type": ["integer"], "minimum": 0, "optional": True,
                       "description": "Lab: when Devin sent the past orders the relay holds (Unix seconds); they can be "
                                      "picked until the order ends."},
        "relay_busy": {"type": ["boolean"], "optional": True,
                       "description": "Lab: DevinDash waits on Devin (a request, a checkout, a discard): words said "
                                      "now are dropped."},
        "cart_pending": {"type": ["boolean"], "optional": True,
                         "description": "Lab: DevinDash holds a cart, with or without its total: words said now "
                                        "change it."},
        "fulfillment": {"type": ["string", "null"], "enum": ["pickup", "delivery", None], "optional": True,
                        "description": "Lab: pickup or delivery, only on a checked reorder whose cart states the one "
                                       "your words named."},
        "pickup_from": text("Lab: where a pickup is picked up, the store's street included (fulfillment pickup only)."),
        "address": text("Lab: the address label on a delivery cart's DELIVER TO line, Home (fulfillment delivery only)."),
        "reorder_of": text("Lab: the restaurant of the past order this cart reorders (only on a checked reorder)."),
        "reorder_ref": text("Lab: that past order's date or reference."),
        "reorder_items": strings(4, "Lab: the cart's items with their customizations (a checked reorder)."),
        "reorder_refused": text("Lab: why there is no Order button (not a reorder of what you picked, not your pickup "
                                "or delivery, or no match)."),
    })
    return lab


# ---- 5. replay fixtures that branch on what you said

def flatten_turns(turns: list) -> list:
    """Every branch as a turn of its own: what the FixtureSummarizer indexes."""
    flat = []
    for turn in turns:
        if isinstance(turn, dict) and "by_option" in turn:
            flat.extend(turn["by_option"].values())
        elif isinstance(turn, dict):
            flat.extend(branch["turn"] for branch in [*turn.get("by_words", []), turn["otherwise"]])
        else:
            flat.append(turn)
    return flat


class LabTurns:
    """The fixture's turns for the FixtureTransport, which takes the next one right after recording what was sent."""

    def __init__(self, turns: list, loop: bool, sent: list[str]):
        self._turns, self._loop, self._sent, self._at = turns, loop, sent, 0

    def __iter__(self):
        return self

    def __next__(self) -> list:
        if self._at >= len(self._turns):
            if not self._loop or not self._turns:
                raise StopIteration
            self._at = 0
        turn = self._turns[self._at]
        self._at += 1
        if not isinstance(turn, dict):
            return turn
        said = (self._sent[-1] if self._sent else "").split("\n\n")[-1]  # your words, after the framing
        if "by_option" in turn:
            branches = turn["by_option"]
            key = chosen_option(said, turn.get("names"))
            return branches.get(key) or branches.get(str(turn.get("default"))) or next(iter(branches.values()))
        branch = next((b for b in turn.get("by_words", []) if re.search(b["when"], said, re.I)), turn["otherwise"])
        if branch.get("restart"):
            self._at = 0  # this answer ends the conversation: the next request starts the fixture over
        return branch["turn"]


def _patch_fixtures(fixture_transport) -> None:
    transport_cls, summarizer_cls = fixture_transport.FixtureTransport, fixture_transport.FixtureSummarizer
    transport_init, summarizer_init = transport_cls.__init__, summarizer_cls.__init__

    def init_transport(self, fixture: dict, log_path, *args, loop: bool = False, **kwargs) -> None:
        transport_init(self, {**fixture, "turns": flatten_turns(fixture["turns"])}, log_path, *args, loop=loop, **kwargs)
        self._turns = LabTurns(fixture["turns"], loop, self.sent)

    def init_summarizer(self, fixture: dict) -> None:
        summarizer_init(self, {**fixture, "turns": flatten_turns(fixture["turns"])})
        # The relay summarizes Devin's text without the lab's lines; index the fixture's text the same way.
        for text, summary in list(self._by_text.items()):
            self._by_text.setdefault(strip_lab_lines(text), summary)

    init_transport.__wrapped__, init_summarizer.__wrapped__ = transport_init, summarizer_init
    transport_cls.__init__, summarizer_cls.__init__ = init_transport, init_summarizer


# ---- install

PATCHED = ("handle_group", "_send_user_text", "_set_state", "state_payload", "_show_cart", "_present_cart", "_confirm",
           "_speak", "_clear_cart", "_end_order", "_finish_discard", "_clear_approval")


def check_hooks(backend: Path) -> None:
    """Fail at start, loudly, when the code no longer has what the patches wrap or call."""
    import order
    import server
    import transport
    missing = [f"OrderRelay.{name}" for name in PATCHED if not callable(getattr(order.OrderRelay, name, None))]
    missing += [f"OrderRelay.{name}" for name in ("busy", "cart_pending")  # state_payload reads both on every state
                if not isinstance(getattr(order.OrderRelay, name, None), property)]
    if not callable(getattr(transport, "framing", None)):
        missing.append("transport.framing")
    if not isinstance(getattr(server, "_SPEC", None), dict) or "state" not in server._SPEC.get("server_to_client", {}):
        missing.append("server._SPEC.server_to_client.state")
    if missing:
        raise SystemExit(f"devindash_lab: the code changed, cannot patch {', '.join(missing)} (in {backend})")


def _his_fixture_module(backend: Path):
    """The tests/fixture_transport.py, loaded by its path as `tests.fixture_transport` (what serve.py imports): a
    `tests` package elsewhere on the path (the lab's, or one some library installed) must not stand in for it."""
    path = backend / "tests" / "fixture_transport.py"
    if not path.exists():
        return None
    module = sys.modules.get("tests.fixture_transport")
    if module is not None and Path(getattr(module, "__file__", "") or "").resolve() == path.resolve():
        return module
    spec = importlib.util.spec_from_file_location("tests.fixture_transport", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["tests.fixture_transport"] = module
    spec.loader.exec_module(module)
    return module


def install(backend: Path) -> None:
    """Patch the modules in this process. Idempotent."""
    backend = Path(backend).resolve()
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    import order
    import server
    import transport
    if getattr(order.OrderRelay, "_lab_patched", False):
        return
    check_hooks(backend)
    transport.framing = lab_framing(transport.framing)
    _patch_relay(order)
    server._SPEC = lab_spec(server._SPEC)
    fixture_transport = _his_fixture_module(backend)
    if fixture_transport is not None:  # replay; live never uses it
        _patch_fixtures(fixture_transport)
    order.OrderRelay._lab_patched = True
    log.info("DevinDash patched in memory: reorder-only framing and carts, protocol copy, branching replay")


# ---- run the server (what devindash_runner.py did, plus install())

def _exit_with_the_lab() -> None:
    """The lab can die without running its cleanup (a signal); then this server must not outlive it."""
    parent = os.getppid()
    while True:
        time.sleep(2)
        if os.getppid() != parent:
            os._exit(0)


def main(argv: list[str]) -> None:
    threading.Thread(target=_exit_with_the_lab, daemon=True).start()
    backend = Path(argv[1]).resolve()
    install(backend)
    import uvicorn
    config = uvicorn.Config
    fd = os.getenv("BEAVER_DEVINDASH_FD")

    def this_mac_only(app, *args, **kwargs):
        kwargs["host"] = "127.0.0.1"
        if fd is not None:  # Dec 15: serve on the lab's socket without ever releasing the port.
            kwargs["fd"] = int(fd)
        return config(app, *args, **kwargs)

    uvicorn.Config = this_mac_only
    sys.argv = [str(backend / "serve.py"), *argv[2:]]
    import serve
    print("DevinDash (lab launcher): reorder only (framing, OPTIONS -> past orders, carts checked against REORDER OF, "
          "ITEMS and pickup or delivery), branching replay; the files untouched", flush=True)
    serve.main()


if __name__ == "__main__":
    main(sys.argv)
