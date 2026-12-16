"""Reorder on the beaver: your past DoorDash orders as buttons, and only a reorder ever reaches the Order button.

Product rule (Dec 3): on the device DevinDash is reorder only. Nobody orders new food on a 2-inch screen (you
need to see it, browse, customize); you recall a past order and order exactly the same again, then confirm here.

The DevinDash server runs from the repo through the lab's launcher (devindash_lab.py), which asks Devin for past
orders only and sends each one to the device in the state: `options` (restaurants), `option_items` (the items with
their customizations), `prices`, `option_dates` (last time) and `option_methods` (pickup or delivery, as DoorDash
fulfilled that past order). The lab turns them into a reorder card: one row per
past order. A touch (after the device's 5 s undo) becomes your next words to DevinDash, in the Mac's voice, the same
way the lab handed it your request. Free text from DevinDash never becomes buttons: a menu of new food is exactly what
the device must not offer.

When the launcher refuses something (state.reorder_refused: a cart that is not a reorder of what you touched, or a
request your past orders cannot match), the lab shows its words with one button: Cancel when there is a cart (it is
discarded), OK when there is none (DevinDash hands the screen back). There is no Order button on that screen.

Your own words on a card are written down by the lab and shown as a draft first (Delete, Redo, Send); only Send hands
them to DevinDash.

Dec 15: live DevinDash checks for missing or stale orders once on start. A tap opens even an old saved list.
Refresh asks Devin for a new one, as does a tap with nothing saved.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("beaver.food")

FOOD_TURN_BASE = 1_000_000  # turns the lab speaks to DevinDash itself; the device ignores their transcripts
CLOSE = {"type": "choice", "id": None}
MIN_WORDS_BYTES = 16_000 * 2 * 3 // 10  # under 0.3 s is a touch, not words (as in device_link)
REFUSED = "The Beaver only orders what you had before. Open DoorDash for something new."
NOT_THE_SAME = "This cart is not the same as your past order. Open DoorDash to check it."
NO_METHOD = "Pick pickup or delivery for this order. Nothing was ordered."
NO_METHOD_LINE = "This cart does not say pickup or delivery. Open DoorDash to check it."
WRONG_METHOD = "This cart is for {cart}, not the {chosen} you picked. Nothing was ordered."
NO_PICKUP_PLACE = "This pickup cart does not give the store's street address. Open DoorDash to check it."
NOT_SENT_METHOD = "Not sent. Pick pickup or delivery."  # a reorder touch that names neither: nothing goes to Devin
METHODS = ("pickup", "delivery")
LIST_WORDS = "Show my recent orders so I can order one again."  # what the lab says to DevinDash to get your list
FRESH_SECONDS = 24 * 3600  # Dec 15: a day, or until a real order is placed
RETRY_SECONDS = 60.0  # after a try that brought no list, a swipe asks nothing for this long (a tap still does)
SAVED_FILE = "doordash.json"  # DoorDashMemory's file in the run folder, next to ORDERS_LOG (watch_serve names both)
# Your words that ask for the list ("show my recent orders"), and the words of a pick from the saved list (saved_choice):
# the launcher reads both (devindash_lab).
LIST_REQUEST = re.compile(r"\bshow\b.*\b(?:recent|past)\s+orders\b", re.I)
SAVED_PICK = re.compile(r"\boption\s+(?:\d|one|two|three)\s+of\s+my\s+recent\s+orders\b", re.I)
SIGNED_OUT = ("DoorDash is signed out on Devin. Reconnect it in the Devin app, then tap the DevinDash page again. "
              "Nothing was ordered.")
# Devin's words when its saved DoorDash sign-in is gone (Dec 4, live: "DoorDash rejected the saved sign-in").
_SIGNED_OUT = re.compile(r"\b(?:sign(?:ed)?[- ]?(?:in|out)|log(?:ged)?[- ]?(?:in|out)|reconnect)\b", re.I)
# The waiting screen until DevinDash says how it is going: at the start, and right after you pick a past order.
WORKING = {"type": "state", "mood": "thinking", "caption": "Sending to Devin", "items_count": 0, "total": None,
           "eta": None, "store": None, "items": [], "dry_run": True}
TITLE = "Order again"  # the card reads "DevinDash · Order again"; never "Reorder" on the beaver (Dec 4)


class FirstUse:
    """Whether this lab has shown the past-orders card yet. The food page explains itself only until then: after one
    use you know it (Dec 4). No marker file (tests): always the first time."""

    def __init__(self, marker=None):
        self._marker = marker

    @property
    def first(self) -> bool:
        return self._marker is None or not self._marker.exists()

    def done(self) -> None:
        if self._marker is not None and not self._marker.exists():
            try:
                self._marker.touch()
            except OSError as exc:
                log.warning("could not mark the food page as seen (%s)", type(exc).__name__)

_PRICE = re.compile(r"\$\s?\d{1,4}(?:,\d{3})*(?:\.\d{2})?")
_OPTIONS_LINE = re.compile(r"^[ \t]*OPTIONS:[ \t]*(\S.*?)[ \t]*$", re.M)
_ACTION = re.compile(r"^(?:yes|no|yeah|nope|ok(?:ay)?|place|confirm|check ?out|cancel|discard|pay|order|buy|submit|"
                     r"keep|remove|empty|stop|go ahead)\b", re.I)
_METHOD_FIELD = re.compile(r"pick[- ]?up|delivery", re.I)


@dataclass(frozen=True)
class PastOrder:
    restaurant: str
    items: str                 # the items with their customizations, as Devin listed them
    price: str | None = None
    last: str | None = None    # when it was last ordered ("Nov 21"), when Devin knows
    method: str | None = None  # "pickup" or "delivery": how DoorDash fulfilled that past order, when Devin knows


@dataclass(frozen=True)
class Menu:
    question: str
    options: tuple[PastOrder, ...]


def _method(field: str | None) -> str | None:
    """"pickup" or "delivery" from a field that is only that word (PICKUP, Pick-up, Delivery); else None."""
    field = (field or "").strip()
    if not _METHOD_FIELD.fullmatch(field):
        return None
    return "pickup" if field[0] in "pP" else "delivery"


def _past_order(restaurant: str, items: str, price: str | None, last: str | None,
                method: str | None = None) -> PastOrder | None:
    restaurant, items = " ".join(restaurant.split()), " ".join(items.split())
    price = (price or "").replace(" ", "") or None
    last = re.sub(r"^(?:last(?:\s+ordered)?|ordered)\s*:?\s*", "", " ".join((last or "").split()), flags=re.I) or None
    if not re.search(r"[A-Za-z]", restaurant) or not re.search(r"[A-Za-z]", items) or len(restaurant) > 60 \
            or len(items) > 160 or _ACTION.match(restaurant) or _ACTION.match(items):
        return None
    if price is not None and not _PRICE.fullmatch(price):
        return None
    return PastOrder(restaurant, items, price, last, method)


def _orders(raw: list[PastOrder | None]) -> tuple[PastOrder, ...] | None:
    """One to three past orders, all readable, none twice."""
    if not 1 <= len(raw) <= 3 or any(o is None for o in raw):
        return None
    keys = [(o.restaurant.casefold(), o.items.casefold()) for o in raw]
    return tuple(raw) if len(set(keys)) == len(keys) else None


def past_orders_line(text: str) -> tuple[PastOrder, ...] | None:
    """The past orders on the last `OPTIONS:` line of a text, in the launcher's framing format:
        OPTIONS: 1) Copper Spit Rotisserie; Chicken salad, no cheese, extra onions; $16.40; Nov 21; PICKUP | 2) ...
    (restaurant; items with customizations; price; last time; PICKUP or DELIVERY, the last two optional). None when
    there is no such line or any entry breaks a rule (1 to 3 entries, a price that is a price, no order actions as
    entries, at most one pickup or delivery)."""
    lines = _OPTIONS_LINE.findall(text or "")
    if not lines:
        return None
    raw = []
    for part in lines[-1].split("|"):
        fields = [f.strip() for f in re.sub(r"^\s*\(?[1-9][.)]\)?\s*", "", part).split(";")]
        # Pickup or delivery is read by its value, never its place, so lines without it still parse; only after the
        # restaurant and the items, so a restaurant called Delivery Co stays a restaurant.
        methods = [i for i in range(2, len(fields)) if _method(fields[i])]
        if len(methods) > 1:
            return None
        method = _method(fields.pop(methods[0])) if methods else None
        if len(fields) not in (3, 4):
            return None
        raw.append(_past_order(fields[0], fields[1], fields[2], fields[3] if len(fields) == 4 else None, method))
    return _orders(raw)


def strip_options_lines(text: str) -> str:
    """The text without its OPTIONS lines: what is left is what gets summarized and spoken."""
    return "\n".join(line for line in text.split("\n") if not _OPTIONS_LINE.fullmatch(line))


def _question(caption: str) -> str:
    """The card has one line for its question: Devin's last question, else a plain one."""
    asked = [s for s in re.split(r"(?<=[.!?])\s+", " ".join(caption.split())) if s.endswith("?")]
    return asked[-1] if asked and len(asked[-1]) <= 60 else "Which one should I order again?"


def _strings(state: dict, key: str, count: int) -> list[str]:
    values = state.get(key)
    values = values if isinstance(values, list) else []
    return [values[i] if i < len(values) and isinstance(values[i], str) else "" for i in range(count)]


def menu_from_state(state: dict) -> Menu | None:
    """The past orders DevinDash offers on a question (mood idle), from the launcher's state fields. Nothing else
    becomes buttons: no caption is ever read as a menu."""
    names = state.get("options")
    if state.get("mood") != "idle" or not isinstance(names, list) or not names:
        return None
    count = len(names)
    items, prices, dates, methods = (_strings(state, key, count)
                                     for key in ("option_items", "prices", "option_dates", "option_methods"))
    orders = _orders([_past_order(str(names[i]), items[i], prices[i], dates[i], _method(methods[i]))
                      for i in range(count)])
    return Menu(_question(state.get("caption") or ""), orders) if orders else None


def spoken_choice(menu: Menu, index: int, method: str | None = None) -> str:
    """What the beaver says to DevinDash for a touched past order: its number, its restaurant and pickup or delivery.
    Devin has the items from its own list, and the launcher checks the cart against that list and against the method
    these words name. Short on purpose (Dec 4): speech recognition changed an article in an item name."""
    order = menu.options[index]
    how = f", for {method}" if method else ""
    return f"Option {index + 1}, from {order.restaurant}{how}."


def saved_choice(menu: Menu, index: int, method: str) -> str:
    """The words for a past order picked from the saved list once DevinDash no longer holds it (its order ended, or a
    restart): the whole order, so Devin builds the cart with no list first, and "option N of my recent orders", which
    makes the launcher put the saved list back as its offer and check the cart against this order (SAVED_PICK)."""
    order = menu.options[index]
    facts = [order.restaurant, order.items, order.price, f"last ordered {order.last}" if order.last else None]
    return f"Option {index + 1} of my recent orders: {', '.join(f for f in facts if f)}. Reorder exactly that, for {method}."


def is_fresh(at: object, now: float) -> bool:
    """A list Devin sent at `at` (Unix seconds) is recent enough to need no Refresh."""
    return isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= now - at < FRESH_SECONDS


def _busy(state: dict) -> bool:
    """DevinDash waits on Devin: words said now would be dropped."""
    return bool(state.get("relay_busy")) or state.get("mood") == "thinking"


def _has_cart(state: dict) -> bool:
    """DevinDash holds a cart: words said now would change it."""
    return state.get("total") is not None or bool(state.get("items_count")) or bool(state.get("cart_pending"))


def _signed_out(state: dict) -> bool:
    """Devin's words say DoorDash's saved sign-in is gone."""
    caption = str(state.get("caption") or "")
    return state.get("mood") == "idle" and "doordash" in caption.lower() and bool(_SIGNED_OUT.search(caption))


def page_plan(state: dict | None, *, now: float, listing: bool = False, saved_at: float | None = None,
              refresh: bool | None = None) -> str | None:
    """What the DevinDash page does when it comes up, from DevinDash's state at that moment (Dec 9).
    show:  a tap outside Refresh opens any saved list. Older firmware (refresh absent) needs a fresh list.
    fetch: DevinDash is free and holds no cart: ask Devin for the list (one message), with a loading screen.
    wait:  the lab's list request is in flight (`listing`), or DevinDash is busy on an empty screen (the discard after a
           dry run): the loading screen, nothing sent; DevinDash's next state decides. Never a request, which a busy
           DevinDash would drop (Sol, Dec 9).
    as_is: a cart (even one whose summary missed its total and items: cart_pending), a result, Devin working on your
           pick, or DevinDash's words while busy: its own screen, nothing sent (words over a cart change the order).
    None:  no state came."""
    if not isinstance(state, dict):
        return None
    if _has_cart(state) or state.get("mood") in ("confirm", "ordered"):
        return "as_is"
    if refresh is False and saved_at is not None and (not _busy(state) or listing):
        return "show"
    if refresh is None and menu_from_state(state) is not None and is_fresh(state.get("options_at"), now):
        return "show"
    if _busy(state):
        quiet = state.get("mood") == "idle" and not state.get("caption")
        return "wait" if (listing and state.get("mood") == "thinking") or quiet else "as_is"
    if refresh is None and is_fresh(saved_at, now):
        return "show"
    return "wait" if listing else "fetch"


@dataclass
class ListFetch:
    """The lab's request for your past orders, shared by every DevinDash session of the lab: one at a time (listing
    until DevinDash answers it, so a second beaver or a reopen waits for the same answer), and a pause after a try that
    brought no list."""
    listing: bool = False
    failed: float | None = None  # time.monotonic() of the last try that brought no list
    owner: FoodChoices | None = None  # Dec 15: a second socket can still see idle while the first voices the request

    def start(self, owner: FoodChoices) -> bool:
        if self.listing:
            return False
        self.listing, self.owner = True, owner
        return True

    def finish(self) -> None:
        self.listing, self.owner = False, None

    def resting(self, now: float) -> bool:
        return self.failed is not None and now - self.failed < RETRY_SECONDS


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


class DoorDashMemory:
    """What the beaver last learned from DoorDash through the real Devin: the past orders Devin read (newest first),
    or that DoorDash was signed out. Kept in a small file so the DevinDash page shows your real last order, never the
    lab's demo carts (Dec 4). No file (replay, tests): nothing is kept."""

    def __init__(self, path: Path | None):
        self._path = path

    def read(self) -> dict:
        try:
            data = json.loads(self._path.read_text()) if self._path else {}
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict) -> None:
        if self._path is None:
            return
        try:
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(self._path)
        except OSError as exc:
            log.warning("could not keep the DoorDash orders (%s)", type(exc).__name__)

    def orders(self, menu: Menu, at: int) -> None:
        """Keep the list and when Devin sent it (Unix seconds)."""
        self._write({"orders": [{"restaurant": o.restaurant, "items": o.items, "price": o.price, "last": o.last,
                                 "method": o.method} for o in menu.options], "at": at, "signed_out": False})

    def empty(self, at: int) -> None:
        """Devin found no past orders: kept like a list, so the page does not ask again for FRESH_SECONDS."""
        self._write({"orders": [], "at": at, "signed_out": False})

    def signed_out(self) -> None:
        self._write({**self.read(), "signed_out": True})

    def mark_stale(self) -> None:
        # Dec 15: keep the rows and their real timestamp for picks. The next list replaces this flag.
        data = self.read()
        if "orders" in data:
            self._write({**data, "stale": True})

    def page(self, now: float) -> dict:
        """Dec 15: the page and the startup check agree on missing, unreadable and stale lists."""
        data = self.read()
        saved = self._saved(data)
        return {"orders": data.get("orders") if saved else None, "signed_out": data.get("signed_out") is True,
                "stale": saved is None or data.get("stale") is True or not is_fresh(saved[1], now)}

    def saved(self) -> tuple[tuple[PastOrder, ...], int] | None:
        """The saved list and when Devin sent it; no orders when Devin found none. None: nothing saved, DoorDash
        signed out, or a file this code cannot read."""
        return self._saved(self.read())

    @staticmethod
    def _saved(data: dict) -> tuple[tuple[PastOrder, ...], int] | None:
        orders, at = data.get("orders"), data.get("at")
        if data.get("signed_out") is True or not isinstance(orders, list) or isinstance(at, bool) \
                or not isinstance(at, (int, float)):
            return None
        if not orders:
            return (), int(at)
        kept = _orders([_past_order(_text(o.get("restaurant")), _text(o.get("items")), _text(o.get("price")),
                                    _text(o.get("last")), _method(_text(o.get("method"))))
                        if isinstance(o, dict) else None for o in orders])
        return (kept, int(at)) if kept else None

    def last_cart(self) -> dict | None:
        """The newest past order, shaped like the lab's last cart: {'items': [{'name', 'quantity'}], 'store'}."""
        orders = self.read().get("orders")
        if not isinstance(orders, list) or not orders or not isinstance(orders[0], dict):
            return None
        first = orders[0]
        items = re.sub(r"^\s*1x\s+", "", str(first.get("items") or ""))
        return {"items": [{"name": items, "quantity": 1}] if items else [], "store": str(first.get("restaurant") or "")}


def _cart_key(state: dict) -> tuple:
    return state.get("total"), state.get("fulfillment"), state.get("reorder_of")


def _disarmed(state: dict) -> dict:
    """The beaver's copy of a cart it must not order: no pickup or delivery (so no Order button) and not confirm."""
    kept = {k: v for k, v in state.items() if k not in ("fulfillment", "pickup_from", "address")}
    return {**kept, "mood": "idle"}


class FoodChoices:
    """The reorder card on one beaver while it orders: built from DevinDash's frames, answered by that beaver's touches."""

    def __init__(
        self,
        send: Callable[[list], Awaitable[None]],
        say_to_dash: Callable[[int, bytes], Awaitable[None]],
        voice: Callable[[str], Awaitable[bytes | None]] | None,
        transcribe: Callable[[bytes], Awaitable[str]] | None,
        fold: Callable[[str], str] = lambda text: text,
        asked: str = "",
        clock: Callable[[], float] = time.monotonic,
        to_dash: Callable[[dict], Awaitable[None]] | None = None,
        end: Callable[[], Awaitable[None]] | None = None,
        first_use: FirstUse | None = None,
        doordash: DoorDashMemory | None = None,
        wall: Callable[[], float] = time.time,
        fetch: ListFetch | None = None,
        page: bool = False,
    ):
        """`page`: opened by the DevinDash page, which shows nothing of DevinDash's until open_page decides (plan_page).
        `fetch`: the lab's list request, shared with every other session. `wall`: Unix time, for how old a list is."""
        self._first_use = first_use       # marked once the past-orders card has been on a beaver
        self._doordash = doordash         # the real orders Devin read, or that DoorDash was signed out (live only)
        self._wall = wall
        self._fetch = fetch if fetch is not None else ListFetch()
        self._planning = page             # until open_page: DevinDash's states are only noted
        self._refresh: bool | None = None  # keep the tap's meaning across a wait for DevinDash to come free
        self.loading = page               # the loading screen (dim saved rows, or "Getting your past orders")
        self._listing = False             # this screen waits on a list request (its own, or one in flight already)
        self._seen_busy = False           # DevinDash was busy since the loading screen came: a free state is its answer
        self._state: dict | None = None   # DevinDash's latest state
        self._menu_at: int | None = None  # when Devin sent the list on the card (options_at)
        self._sent_method: str | None = None  # pickup or delivery, sent with your last touch on a past order
        self._mismatch: tuple | None = None  # the cart whose hold was kept back: shown with no Order while it stays
        self._spoke_free = False          # you spoke while DevinDash was free: its next state says if Devin got it
        self._send = send                 # frames to this beaver
        self._say_to_dash = say_to_dash   # (turn, pcm): one push-to-talk turn to DevinDash
        self._voice = voice               # text -> PCM in the Mac's voice
        self._transcribe = transcribe     # PCM -> text; None: no speech key, your words go to DevinDash as today
        self._fold = fold                 # the device font is ASCII
        self._clock = clock
        self._to_dash = to_dash           # a device frame for DevinDash (the refusal's Cancel)
        self._end = end                   # hand the screen back now (the refusal's OK)
        self.menu: Menu | None = None
        self.card: dict | None = None     # the reorder card, or a refusal, up now
        self.draft: dict | None = None    # your words over it, until Send or Delete
        self.asked = asked                # what you asked DevinDash for last, for the working screen
        self._said = asked                # the exact words DevinDash got last (its first caption repeats them)
        self._since: float | None = None  # when the current wait for Devin began
        self._refusal: tuple | None = None
        self._recording: bytearray | None = None
        self._turns = FOOD_TURN_BASE
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._closed = False

    @property
    def shown(self) -> bool:
        """A card of ours is on the beaver: it must go when DevinDash hands the screen back."""
        return self.card is not None or self.draft is not None

    def close(self) -> bool:
        """DevinDash handed the screen back: nothing more goes to this beaver from here. True when a card of ours was
        up (the caller replaces it)."""
        shown, self._closed = self.shown, True
        self.menu = self.card = self.draft = None
        self.loading = self._planning = False
        if self._fetch.owner is self:
            self._fetch.owner = None  # the request can still finish in DevinDash after Close
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:  # the refusal's OK ends DevinDash from inside a task of ours: let it finish
                task.cancel()
        return shown

    async def _to_beaver(self, frames: list) -> None:
        if not self._closed:
            await self._send(frames)

    # ---- DevinDash -> the beaver

    def frames(self, frames: list) -> list:
        """DevinDash's frames for the beaver, with the reorder card (or a refusal) put up or taken down after each
        state, and the working screen's facts after a state where Devin works."""
        out: list = []
        for frame in frames:
            if self._mismatch is not None and isinstance(frame, dict) and frame.get("type") == "state":
                if frame.get("mood") == "confirm" and _cart_key(frame) == self._mismatch and not self._closed:
                    # The cart whose hold was kept back, again: still no Order, and its notice with Cancel stays up.
                    self._state = frame
                    out.append(_disarmed(frame))
                    continue
                self._mismatch = None
            out.append(frame)
            if not isinstance(frame, dict) or self._closed:
                continue
            if frame.get("type") == "transcript" and isinstance(frame.get("turn"), int) \
                    and isinstance(frame.get("text"), str) and frame["text"].strip():
                self._said = frame["text"].strip()  # the words as DevinDash heard them: its next caption repeats them
                if frame["turn"] < FOOD_TURN_BASE:
                    self.asked = self._said  # your own words (a touch keeps its past order's name)
                    # They may change pickup or delivery ("make it pickup"), but only if Devin gets them: said while
                    # DevinDash was free, and Devin at work in its next state. Words it drops ("yes, order it" on the
                    # cart) keep the touch's method (Sol, Dec 9).
                    self._spoke_free = not _busy(self._state or {})
            elif frame.get("type") == "state":
                if self._spoke_free:
                    self._spoke_free = False
                    if _busy(frame):
                        self._sent_method = None  # Devin took your words: from here the cart's method is theirs
                self._state = frame
                if self._planning:
                    continue  # open_page decides what the page shows first
                if self.loading:
                    out += self._while_loading(frame)
                else:
                    if not _busy(frame) and self._fetch.owner is None:
                        self._fetch.listing = False  # whatever the list request brought is on screen now
                    out += self._after_state(frame)
                status = self._working(frame)
                if status is not None:
                    out.append(status)
        return out

    def status(self, step: str = "Sending to Devin", phase: str = "working") -> dict:
        """The working screen's facts (lab firmware): what you asked for, Devin's latest step, how long so far, and the
        phase, which decides what it may promise ("Nothing is ordered yet" only while working, before any checkout)."""
        elapsed = int(self._clock() - self._since) if self._since is not None else 0
        return {"type": "food", "asked": self._fold(self.asked)[:80], "step": self._fold(step)[:80], "phase": phase,
                "elapsed": max(0, elapsed)}

    def _working(self, state: dict) -> dict | None:
        if state.get("mood") != "thinking":
            self._since = None
            return None
        if self._since is None:
            self._since = self._clock()  # a new wait: the minutes count from here
        caption = (state.get("caption") or "").strip()
        lower = caption.lower()
        phase = "listing" if self.loading else "placing" if lower.startswith("placing") \
            else "discarding" if lower.startswith("discarding") else "working"
        plain = lambda text: " ".join(re.findall(r"[\w']+", text.casefold()))  # noqa: E731
        # DevinDash's first caption repeats your words; the screen already shows them under "You asked for".
        step = "Devin has your request" if not caption or plain(caption) == plain(self._said) else caption.rstrip(".…")
        return self.status(step, phase)

    def _after_state(self, state: dict) -> list:
        if self._closed:
            return []
        why = state.get("reorder_refused")
        if isinstance(why, str) and why.strip():
            has_cart = state.get("total") is not None
            key = (why, has_cart)
            if self.card is not None and self._refusal == key:
                return []
            self.menu, self.draft, self._refusal = None, None, key
            self.card = self._note(why, "Cancel" if has_cart else "OK")
            log.info("food: refused (%s), no Order button", "a cart" if has_cart else "no cart")
            return [self.card]
        self._refusal = None
        menu = menu_from_state(state)
        if menu is None and _signed_out(state):
            # Devin cannot read your orders: say so on a card that stays until OK, instead of a line that goes by
            # (Dec 4, live: muted, the "reconnect DoorDash" line was missed and the beaver looked stuck).
            if self.card is not None and self.card.get("question") == SIGNED_OUT:
                return []
            self.menu, self.draft = None, None
            self.card = self._note(SIGNED_OUT, "OK")
            log.info("food: DoorDash is signed out on Devin")
            if self._doordash is not None:
                self._doordash.signed_out()
            return [self.card]
        if menu is not None and self.card is not None and menu == self.menu:
            return []  # the same question again (a reconnect, a repeat)
        if menu is not None:
            at = state.get("options_at")
            self._menu_at = at if isinstance(at, int) else None
            log.info("food: %d past orders as buttons", len(menu.options))
            if self._doordash is not None:
                self._doordash.orders(menu, self._menu_at if self._menu_at is not None else int(self._wall()))
            return [self._put_up(menu)]
        if self.shown:  # the question went away (Devin is working, a cart, an error): its buttons go too
            self.menu = self.card = self.draft = None
            return [CLOSE]
        return []

    def _put_up(self, menu: Menu, loading: bool = False) -> dict:
        self.menu, self.draft = menu, None
        self.card = self._card(menu, loading=loading)
        if self._first_use is not None and not loading:
            self._first_use.done()
        return self.card

    def _note(self, text: str, button: str) -> dict:
        """A card with words and one button, and no Order button anywhere: a refusal, a sign-out."""
        return {"type": "choice", "id": f"food-refused:{secrets.token_hex(5)}", "agent": "DevinDash", "title": TITLE,
                "question": self._fold(text)[:160], "options": [button], "style": "refused", "other": False}

    def _card(self, menu: Menu, question: str | None = None, loading: bool = False) -> dict:
        """The reorder card. `loading`: saved rows shown dim (not touchable) while Devin is asked for newer ones."""
        fold = self._fold
        return {
            "type": "choice", "id": f"food:{secrets.token_hex(5)}", "agent": "DevinDash", "title": TITLE,
            "question": fold(question or menu.question)[:120],
            # "Not now" last: a way out without speaking (round-2 user test, Dec 3)
            "options": [fold(o.restaurant)[:60] for o in menu.options] + ["Not now"],
            "details": [fold(o.items)[:160] for o in menu.options] + [""],
            "prices": [fold(o.price or "") for o in menu.options] + [""],
            "dates": [fold(o.last or "") for o in menu.options] + [""],
            "methods": [o.method or "" for o in menu.options] + [""],  # each one's own: the switch starts there
            "loading": loading,
            "style": "reorder", "other": False,  # no Other button: hold anywhere on the card to say something else
        }

    # ---- the DevinDash page

    def _saved(self) -> tuple[tuple[PastOrder, ...], int] | None:
        return self._doordash.saved() if self._doordash is not None else None

    def plan_page(self, refresh: bool | None = None) -> str | None:
        """What the page does now (page_plan), from DevinDash's first state on this socket."""
        state, saved = self._state, self._saved()
        if refresh is None and self._doordash is not None and self._doordash.read().get("stale") is True:
            refresh = True  # older firmware asks again after a real order too
        self._refresh = refresh
        if state is not None and not _busy(state) and self._fetch.owner is None:
            self._fetch.listing = False  # DevinDash is free: whatever the last list request brought is in this state
        plan = page_plan(state, now=self._wall(), listing=self._fetch.listing, saved_at=saved[1] if saved else None,
                         refresh=refresh)
        self._listing = plan == "wait" and self._fetch.listing
        return plan

    async def open_page(self, plan: str) -> None:
        """Put up what plan_page decided. On a fetch, show the loading screen before asking Devin."""
        if self._closed:
            return
        self._planning = False
        state = self._state or {}
        if self._listing and not self._fetch.listing:
            # Dec 15: the background answer arrived while the beaver was hiding its board.
            plan = "show" if self._saved() is not None else "as_is"
        if plan == "as_is":
            self.loading = False
            await self._to_beaver(self._after_state(state) + [self._working(state) or self.status()])
            return
        if plan == "show":
            self.loading = False
            rows = self._show_saved() if self._refresh is False or not menu_from_state(state) else self._after_state(state)
            await self._to_beaver([self.status("")] + rows)
            return
        self.loading, self._seen_busy = True, _busy(state)
        # Waiting on a request in flight (page_plan's listing case), not on a discard: DevinDash free with no list
        # after it is a failed try, not the moment to ask.
        ask = plan == "fetch" and self._fetch.start(self)
        self._listing = self._fetch.listing
        self._said = LIST_WORDS  # DevinDash's caption while it lists repeats them: not a step to show
        await self._to_beaver(self._loading_screen(state))
        if ask:
            await self._ask_list()

    def _loading_screen(self, state: dict) -> list:
        """The rows on hand (DevinDash's own older list, else the saved one) dim under "Checking DoorDash", else the
        working screen's "Getting your past orders"."""
        saved = self._saved()
        rows = menu_from_state(state) or (Menu(_question(""), saved[0]) if saved and saved[0] else None)
        if rows is None:
            self.menu = self.card = None
            return [self.status("", "listing"), WORKING]
        return [self.status("", "listing"), self._put_up(rows, loading=True)]

    def _show_saved(self) -> list:
        """The saved list: the card at once. A pick from it names the order in full when
        DevinDash no longer holds the list (_chosen). Devin found none: the refusal's words, with OK."""
        saved = self._saved()
        if saved is None:
            return []
        orders, self._menu_at = saved
        if not orders:
            self.menu, self.card = None, self._note(REFUSED, "OK")
            return [self.card]
        log.info("food: %d saved past orders as buttons, no Devin message", len(orders))
        return [self._put_up(Menu(_question(""), orders))]

    def _while_loading(self, state: dict) -> list:
        """DevinDash's state under the loading screen. The list, a refusal, a sign-out or a cart ends it. DevinDash free
        with no list request in flight: decide again (the saved list, or one request). A list request that ended with
        no list: a failed try (swipes rest RETRY_SECONDS), and DevinDash's own words show."""
        if _busy(state):
            self._seen_busy = True
            return []  # the dim rows or "Getting your past orders" stay
        answered = _has_cart(state) or menu_from_state(state) is not None \
            or bool(state.get("reorder_refused")) or _signed_out(state)
        if not answered and not self._listing:
            return self._decide_again(state)
        if not answered and not self._seen_busy and state.get("mood") != "error":
            return []  # the request has not reached DevinDash yet
        asked, self._listing, self.loading = self._listing, False, False
        self._fetch.finish()
        if not answered:
            self._fetch.failed = self._clock()
            log.info("food: Devin sent no list of past orders this time")
        elif asked and state.get("reorder_refused") and state.get("total") is None and self._doordash is not None:
            self._doordash.empty(int(self._wall()))  # NO MATCH to "my recent orders": there are none
        self.menu = None  # the list that came is a new card, even with the same orders as the dim rows
        return self._after_state(state)

    def _decide_again(self, state: dict) -> list:
        plan = self.plan_page(self._refresh)
        if plan == "show":
            self.loading = False
            return self._show_saved()
        if plan == "as_is":
            self.loading = False
            return self._after_state(state)
        self._listing = True
        self._seen_busy = False
        if self._fetch.start(self):
            self._spawn(self._ask_list())
        return []

    async def _ask_list(self) -> None:
        """One message to Devin for your past orders, under the loading screen. Not sent: back to the agents, and
        swipes rest RETRY_SECONDS."""
        async with self._lock:
            try:
                pcm = await self._voice(LIST_WORDS) if self._voice else None
                if self._closed or not self.loading:
                    return  # the socket ended or the answer arrived while the Mac was speaking
                if pcm:
                    self._turns += 1  # the lab's own turn: "Your past orders" stays under YOU ASKED FOR
                    self._said = LIST_WORDS
                    await self._say_to_dash(self._turns, pcm)
                    log.info("food: asked Devin for your past orders")
                    return
            except Exception as exc:
                log.warning("food: could not ask Devin for your past orders (%s)", type(exc).__name__)
        self._listing = self.loading = False
        self._fetch.finish()
        self._fetch.failed = self._clock()
        if self._end is not None:
            await self._end()

    # ---- the beaver -> DevinDash

    def accepts_voice(self, card_id: str) -> bool:
        """Only the presented reorder card or its own draft may take this reply."""
        return self.menu is not None and not self.loading and (self.draft or self.card or {}).get("id") == card_id

    async def from_device(self, frame: dict | bytes) -> bool:
        """True when the frame was for a card of ours (it never reaches DevinDash, whose server closes the socket on a
        frame type it does not know, such as `choose`)."""
        if isinstance(frame, bytes):
            if self._recording is None:
                return False
            if len(self._recording) < 15 * 16_000 * 2:
                self._recording += frame
            return True
        kind = frame.get("type")
        if kind == "choose":
            self._spawn(self._chosen(frame.get("id"), frame.get("index"), frame.get("method")))
            return True
        fulfillment = (self._state or {}).get("fulfillment")
        if kind == "confirm_hold" and self._sent_method is not None and fulfillment != self._sent_method:
            # The cart is not the pickup or delivery you touched (Devin heard the words otherwise): the hold never
            # reaches DevinDash (Sol, Dec 9).
            log.warning("food: hold dropped, the cart is %s and you picked %s", fulfillment, self._sent_method)
            if fulfillment:
                # A checked cart for the other one, which nothing else stops: say why, with Cancel. With no checked
                # cart the launcher's own refusal is already up and would ignore the hold anyway.
                # The beaver draws a card only outside confirm: it gets the cart as not ready to order first, so the
                # notice shows instead of a cart whose Order does nothing (Sol, Dec 9).
                self.menu, self.draft = None, None
                self.card = self._note(WRONG_METHOD.format(cart=fulfillment, chosen=self._sent_method), "Cancel")
                self._mismatch = _cart_key(self._state)
                self._spawn(self._to_beaver([_disarmed(self._state), self.card]))
            return True
        if kind == "ptt_end" and self._recording is not None:
            pcm, self._recording = bytes(self._recording), None
            self._spawn(self._heard(frame.get("turn"), pcm))
            return True
        if kind == "ptt_cancel" and self._recording is not None:
            self._recording = None
            return True
        if kind == "ptt_start" and self.menu is not None and not self.loading and self._transcribe is not None \
                and isinstance(frame.get("turn"), int):
            # Your words on the reorder card: written down here and shown as a draft, never sent blind.
            self._recording = bytearray()
            return True
        return False

    async def _heard(self, turn: object, pcm: bytes) -> None:
        text = ""
        try:
            text = (await self._transcribe(pcm)).strip() if len(pcm) >= MIN_WORDS_BYTES else ""
        except Exception as exc:
            log.warning("food: transcription failed (%s)", type(exc).__name__)
        await self.show_draft(turn, text)

    async def show_draft(self, turn: object, text: str) -> None:
        frames: list = [{"type": "transcript", "turn": turn, "text": ""}]  # the device's "Writing down..." ends
        if text and self.shown:
            self.draft = {
                "type": "choice", "id": f"food-draft:{secrets.token_hex(5)}", "agent": "DevinDash",
                "title": "Your words for DevinDash", "question": self._fold(text)[:1200], "options": ["Delete", "Send"],
                "other": True, "other_label": "Redo", "compact": True, "words": text,
            }
            frames.append({k: v for k, v in self.draft.items() if k != "words"})
        await self._to_beaver(frames)

    async def _chosen(self, card_id: object, index: object, method: object = None) -> None:
        if not isinstance(index, int):
            return
        if self.draft is not None and card_id == self.draft["id"]:
            if index == 1:  # Send
                await self._hand(self.draft["words"], self.draft["words"])
            elif index == 0:  # Delete: only the words go; the past orders are back
                self.draft = None
                await self._to_beaver([self.card or CLOSE])
            return
        if self.card is not None and card_id == self.card["id"] and self.card.get("style") == "refused" and index == 0:
            cancel = self.card["options"] == ["Cancel"]
            self.card, self._refusal = None, None
            await self._to_beaver([CLOSE])
            if cancel and self._to_dash is not None:
                await self._to_dash({"type": "cancel"})  # DevinDash discards the cart
            elif not cancel and self._end is not None:
                await self._end()  # nothing to discard: back to the agents
            return
        if self.card is not None and card_id == self.card["id"] and self.menu and index == len(self.menu.options):
            self.menu = self.card = self.draft = None  # "Not now": nothing was chosen, back to the agents
            await self._to_beaver([CLOSE])
            if self._end is not None:
                await self._end()
            return
        if self.card is not None and card_id == self.card["id"] and self.menu and 0 <= index < len(self.menu.options) \
                and not self.card.get("loading"):  # dim rows wait for the fresh list: nothing is sent
            if method not in METHODS:
                # The beaver never guesses where your food goes (Dec 9): the card again, nothing to Devin.
                self.draft = None
                self.card = self._card(self.menu, NOT_SENT_METHOD)
                await self._to_beaver([self.card])
                return
            order = self.menu.options[index]
            # DevinDash still holds this list: its number is enough. Else (its order ended, a restart) the whole order,
            # and the launcher puts the saved list back as its offer.
            words = spoken_choice(self.menu, index, method) if self._menu_at == (self._state or {}).get("options_at") \
                else saved_choice(self.menu, index, method)
            await self._hand(words, f"{method.capitalize()} from {order.restaurant}", method)
        # Anything else is a card that is gone: nothing is sent.

    async def _hand(self, text: str, asked: str, method: str | None = None) -> None:
        """Your choice to DevinDash as one spoken turn. The card closes only once DevinDash has it: the device shows
        "Sending..." until then, never "Sent". `method`: the pickup or delivery the touch named, which the cart must
        state before a hold reaches DevinDash."""
        async with self._lock:
            pcm = None
            try:
                pcm = await self._voice(text) if self._voice else None
                if pcm:
                    self._turns += 1
                    self.asked, self._said = asked, text  # before: DevinDash's next caption may come back at once
                    await self._say_to_dash(self._turns, pcm)
            except Exception as exc:
                log.warning("food: could not hand the choice to DevinDash (%s)", type(exc).__name__)
                pcm = None
            if not pcm:
                # Not sent: say so on the card, with its buttons back, so you can touch again or speak.
                if self.menu is not None:
                    self.draft = None
                    self.card = self._card(self.menu, "Not sent. Try again, or hold and say it.")
                    await self._to_beaver([self.card])
                return
            log.info("food: handed a choice to DevinDash")
            self._sent_method = method
            self.menu = self.card = self.draft = None
            # Straight to the waiting screen: DevinDash's own state still holds the old question for a few seconds,
            # which looked like the pick had not been taken (live, Dec 4).
            await self._to_beaver([CLOSE, self.status("Sending your choice to Devin"), WORKING])

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
