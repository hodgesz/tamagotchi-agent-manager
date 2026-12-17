"""The idle carousel: what a lab-firmware beaver shows when no agent is running (the board's "idle" field).

Views the device swipes between: Today (agent time by the hour), Limits (room left on Claude and Codex), Queue
(your pull requests waiting on people), The dam (PRs merged this week) and Hungry (the beaver orders food), plus
Night, a dim clock after a quiet while. idle_board is pure: everything comes from the snapshot and the readings
passed in. Every string is ASCII (the device font has nothing else) and trimmed to the board contract's limits.
"""
from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable
from pathlib import Path

from device_link import ascii_text
from usage import pace_tone, window_tone
from watch import milestone_line

ACTIVE_AFTER = 120.0    # seconds since the last session change (or the lab's start) before the carousel shows
NIGHT_AFTER = 600.0     # seconds of quiet before Night may show
NIGHT_FROM, NIGHT_UNTIL = 19, 7  # from 7 PM to 7 AM Night may show at once
MEALS = ((11 * 3600 + 1800, 13 * 3600 + 1800), (18 * 3600, 20 * 3600))  # Hungry is home at lunch and dinner
ORDER = ("today", "limits", "queue", "dam", "hungry")
V1_PAGES = ("limits", "hungry")  # v1 (Dec 1): main board -> Limits -> Food; the rest waits for a later version
TITLE, LINE, ROW, LABEL = 24, 52, 40, 10  # the contract's string limits
LAST = 110  # the last order: the device field holds 111 characters and slides a long one
BUSY = ("working", "waiting", "error")
ICONS = ("fail", "you", "ready", "run", "wait")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# Past orders only on the beaver (Dec 3). The page explains that only until the first use, and never says
# "Reorder" (Dec 4): after one use you know it.
HINT = "Tap to see your past orders, then pick one."
LOAD_HINT = "Tap to load your past orders."
ORDER_NOTE = "Only past orders. You confirm before it orders."
NO_ORDER = ""  # no last order: no card
SIGNED_OUT_HINT = "DoorDash is signed out. Reconnect it in Devin."  # what Devin said on the last try (Dec 4)
SIGNED_OUT_NOTE = "Then tap here to see your past orders."
ORDER_TAIL = 64 * 1024  # bytes read from the end of the DevinDash log


def fit(text: object, limit: int, dots: bool = False) -> str:
    """ASCII on one line, at most `limit` characters: cut at a word when one ends near the limit, with '...' if `dots`."""
    plain = " ".join(ascii_text(str(text) if text is not None else "").split())
    if len(plain) <= limit:
        return plain
    room = max(1, limit - 3) if dots else limit
    cut = plain[:room]
    if plain[room] != " ":
        space = cut.rfind(" ")
        if space >= room * 0.6:
            cut = cut[:space]
    cut = cut.rstrip(" ,;:-.")
    return cut + "..." if dots else cut


def first_fit(limit: int, *variants: str) -> str:
    """The first variant that fits, else the last one trimmed."""
    for text in variants:
        if len(fit(text, 10_000)) <= limit:
            return fit(text, limit)
    return fit(variants[-1], limit)


def named(before: str, name: str, after: str, limit: int) -> str:
    """before + name + after in `limit` characters, shortening only the name (a repo, a dish) with '...'."""
    before, after = ascii_text(before), ascii_text(after)
    return fit(before + fit(name, max(6, limit - len(before) - len(after)), dots=True) + after, limit)


def busy_text(seconds: float) -> str:
    """'5h 07m' or '45m': agent time on the idle screens."""
    total = max(0, int(seconds)) // 60
    return f"{total // 60}h {total % 60:02d}m" if total >= 60 else f"{total}m"


def clock_at(epoch: float, now: float, local: Callable = time.localtime) -> str:
    """'6:30 PM' today, 'Wed 10 PM' on another day, to the nearest minute."""
    t = local(int(epoch + 30) // 60 * 60)
    hour = t.tm_hour % 12 or 12
    text = (f"{hour}:{t.tm_min:02d}" if t.tm_min else f"{hour}") + (" AM" if t.tm_hour < 12 else " PM")
    return text if tuple(t[:3]) == tuple(local(now)[:3]) else f"{DAYS[t.tm_wday]} {text}"


# DevinDash's log: the last cart, for "Last time: ..."


def last_cart(path: Path, tail: int = ORDER_TAIL) -> dict | None:
    """The cart of the latest order in DevinDash's orders.jsonl ({'items': [{'name', 'quantity'}], 'store'}), reading
    only its tail. A cart counts only once a `confirm` (the order went out, or its dry run) follows it: a cart you
    cancelled or left is not your last order (Codex review, Dec 4)."""
    try:
        with open(path, "rb") as f:
            start = max(0, f.seek(0, 2) - tail)
            f.seek(start)
            lines = f.read().split(b"\n")
    except OSError:
        return None
    ordered = False
    for line in reversed(lines[1:] if start else lines):  # a tail starts mid-line
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("kind") == "confirm":
            ordered = True
            continue
        if not ordered or not isinstance(entry, dict) or entry.get("kind") != "cart" or not isinstance(entry.get("items"), list):
            continue
        items = [{"name": str(i["name"]), "quantity": i.get("quantity") if isinstance(i.get("quantity"), int) else 1}
                 for i in entry["items"] if isinstance(i, dict) and i.get("name")]
        store = str(entry.get("store") or "")
        if items or store:
            return {"items": items, "store": store}
    return None


class OrderLog:
    """last_cart, read again only when the log changed."""

    def __init__(self, path: Path | None):
        self._path = path
        self._stamp: tuple | None = None
        self._cart: dict | None = None

    def latest(self) -> dict | None:
        if self._path is None:
            return None
        try:
            st = self._path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return None
        if stamp != self._stamp:
            self._stamp, self._cart = stamp, last_cart(self._path)
        return self._cart


# The views


def today_view(worked: dict, hours: list[int] | None, lt) -> dict:
    """Agent time today, and the busy minutes of each hour from `start` to now (the last one is the current hour)."""
    busy, peak = int(worked.get("busy", 0) or 0), int(worked.get("peak", 0) or 0)
    minutes = [min(60, max(0, int(m))) for m in (hours or [])[:24]]
    minutes += [0] * (24 - len(minutes))
    now_hour = lt.tm_hour
    first = next((h for h, m in enumerate(minutes) if m > 0), 8)
    start = max(min(8, first, now_hour), now_hour - 15)  # the current hour always fits in 16 bars
    slots = min(16, max(12, now_hour - start + 1))
    if busy >= 3600:
        line = milestone_line(busy // 3600).replace(" of agent work today", "")  # "Five hours. Your agents are busy beavers."
    elif busy >= 60:
        line = f"{busy // 60} minutes so far. Warming up."
    else:
        line = "No agent work yet today."
    return {
        "busy": busy_text(busy),
        "peak": f"up to {peak} agents at once" if peak > 1 else "one agent at a time" if peak == 1 else "",
        "line": fit(line, LINE), "start": start, "hours": minutes[start:now_hour + 1], "slots": slots,
    }


def _row(label: str, pct: object, tone: str, note: str, value: str = "") -> dict:
    row = {"label": fit(label, LABEL), "pct": max(0, min(100, int(round(float(pct))))), "tone": tone, "note": fit(note, LINE)}
    if value:  # an amount with no limit to measure it against: drawn instead of the percent, with no bar
        row["value"] = fit(value, 12)
    return row


def _amount(used: float, unit: str) -> str:
    return f"${used:,.2f}" if unit == "usd" else f"{used:,.1f} ACUs"


def _devin_rows(devin: object, now: float, local: Callable) -> list[dict]:
    """This month's Devin use (devin_usage.DevinUsage.view): a percent with DEVIN_LIMIT, else the amount."""
    if not isinstance(devin, dict) or not isinstance(devin.get("used"), (int, float)):
        return []
    used, unit, limit = float(devin["used"]), str(devin.get("unit") or "acu"), devin.get("limit")
    resets = devin.get("resets_at")
    if isinstance(resets, (int, float)) and resets > now:  # a month away: the date, not a weekday ("resets Jan 1")
        lt = local(resets)
        note = f"resets {time.strftime('%b', lt)} {lt.tm_mday}"
    else:
        note = ""
    if isinstance(limit, (int, float)) and limit > 0:
        pct = used / limit * 100
        tone = "dim" if devin.get("stale") else window_tone(pct)
        amounts = f"{_amount(used, unit)} of {_amount(limit, unit)}"
        return [_row("Month", pct, tone, f"{amounts}, {note}" if note else amounts)]
    return [_row("Month", 0, "dim" if devin.get("stale") else "normal", note, _amount(used, unit))]


def limits_view(usage: dict | None, codex_windows: list[dict] | None, now: float, local: Callable = time.localtime,
                devin: dict | None = None) -> dict:
    """What each plan has used: Claude from its usage endpoint (5 hours, week, Fable), Codex from its own app, Devin
    this month from its sessions. With no reading yet the page still shows and says so (Codex, Dec 4)."""
    groups, five, over = [], [], []  # five: (agent, percent) per five-hour window; over: agents over weekly pace
    old = False

    def when(epoch: object) -> str:
        return clock_at(float(epoch), now, local) if isinstance(epoch, (int, float)) and epoch > now else ""

    if usage:
        old = bool(usage.get("stale"))  # an old reading is drawn dim and never says there is plenty of room
        tones = usage.get("tones") or {}
        hourly = usage.get("window") == "five hour"
        # (label, percent, its key in tones, its reset, who the sub line names)
        limits = [("5 hours" if hourly else "Week", usage.get("used"), "used", usage.get("resets_at"), "Claude"),
                  ("Week", usage.get("week") if hourly else None, "week", usage.get("week_resets_at"), "Claude"),
                  ("Fable", usage.get("fable"), "fable", usage.get("fable_resets_at"), "Fable")]
        rows = []
        for label, pct, key, resets_at, agent in limits:
            if not isinstance(pct, (int, float)):
                continue
            tone = "dim" if old else str(tones.get(key) or ("normal" if label == "5 hours" else "dim"))
            if label == "5 hours":
                note = f"resets {when(resets_at)}" if when(resets_at) else ""  # "back to zero" read oddly (Dec 4)
                if not old:
                    five.append((agent, pct))
            else:
                # Only when it resets: the color already says the pace (Dec 4: no "ahead of pace" words).
                note = f"resets {when(resets_at)}" if when(resets_at) else ""
                if tone == "over":
                    over.append(agent)
            rows.append(_row(label, pct, tone, note))
        groups.append({"logo": "claude", "rows": rows})
    codex_rows = []
    for w in codex_windows or []:
        if not isinstance(w, dict) or not isinstance(w.get("used"), (int, float)):
            continue
        if w.get("label") == "5h":
            codex_rows.append(_row("5 hours", w["used"], window_tone(w["used"]),
                                   f"resets {when(w.get('resets_at'))}" if when(w.get("resets_at")) else ""))
            five.append(("Codex", w["used"]))
        elif w.get("label") == "wk":
            tone_wk = pace_tone(w["used"], w.get("resets_at"), now)
            codex_rows.append(_row("Week", w["used"], tone_wk,
                                   f"resets {when(w.get('resets_at'))}" if when(w.get("resets_at")) else ""))
            if tone_wk == "over":
                over.append("Codex")
    if codex_rows:
        groups.append({"logo": "codex", "rows": codex_rows})
    devin_rows = _devin_rows(devin, now, local)
    if devin_rows:
        groups.append({"logo": "devin", "rows": devin_rows})
    if not groups:  # missing data is not zero use: no bars, just why the page is empty
        return {"title": "Usage", "sub": "No usage readings yet. They show up within a few minutes.", "groups": []}
    close = max((f for f in five if f[1] >= 70), key=lambda f: f[1], default=None)
    if close:
        sub = f"Getting close on {close[0]}'s 5 hours"
    elif over:
        sub = f"{over[0]} is over pace this week"
    elif old:
        sub = "Claude's reading is old. Is the Mac online?"
    else:
        sub = "Plenty for a long task right now"
    return {"title": "Usage", "sub": fit(sub, LINE), "groups": groups}  # "Usage", not "Limits" (Dec 4)  # the numbers are what is used, not what is left


def _queue(view: object) -> dict | None:
    if not isinstance(view, dict):
        return None
    rows = [{"icon": r.get("icon") if r.get("icon") in ICONS else "wait", "title": fit(r.get("title"), ROW, dots=True),
             "where": fit(r.get("where"), ROW), "age": max(0, int(r.get("age") or 0))}
            for r in (view.get("rows") or [])[:3] if isinstance(r, dict)]
    return {"title": fit(view.get("title") or "Waiting on people", TITLE, dots=True), "sub": fit(view.get("sub"), LINE),
            "rows": rows, "empty": fit(view.get("empty"), LINE), "footer": fit(view.get("footer"), LINE)}


def _dam(view: object) -> dict | None:
    if not isinstance(view, dict):
        return None
    return {"title": fit(view.get("title") or "This week's dam", TITLE, dots=True), "sub": fit(view.get("sub"), LINE),
            "logs": max(0, int(view.get("logs") or 0)), "ticker": fit(view.get("ticker"), LINE),
            "empty": fit(view.get("empty"), LINE)}


def order_text(cart: dict | None) -> str:
    """'Last time: squash and pinto bean burrito - Demo Taqueria', shortening the dish to fit."""
    if not cart:
        return NO_ORDER
    count = lambda i: i["quantity"] if isinstance(i.get("quantity"), int) else 1  # noqa: E731
    items = ", ".join(f"{count(i)}x {i['name']}" if count(i) > 1 else str(i["name"])
                      for i in cart.get("items") or [] if isinstance(i, dict) and i.get("name"))
    store = fit(cart.get("store"), 26, dots=True)
    if not items:
        return fit(f"Last time: {store}", LINE) if store else NO_ORDER
    after = f" - {store}" if store else ""
    # The whole dish where it fits the device's field (110 characters): the food page slides a long one, like chat names
    # (Dec 4: cutting off a long dish name hid the rest of the order).
    return first_fit(LAST, f"Last time: {items}{after}", named("Last time: ", items, after, LAST))


def recent_orders(orders: object) -> list[dict]:
    """Up to three past orders Devin read from DoorDash, for the DevinDash page: restaurant, items, when."""
    out = []
    for o in orders if isinstance(orders, list) else []:
        if isinstance(o, dict) and o.get("restaurant"):
            items = re.sub(r"^\s*1x\s+", "", str(o.get("items") or ""))
            out.append({"restaurant": fit(o["restaurant"], 40, dots=True), "items": fit(items, LAST, dots=True),
                        "when": fit(o.get("last") or "", 12)})
    return out[:3]


def hungry_view(busy: int, cart: dict | None, lt, first: bool = True, signed_out: bool = False,
                recent: list | None = None, stale: bool = False) -> dict:
    """Dec 15: the hint says what a tap does. Stale rows can still be picked."""
    lines = ([f"Your agents worked {busy_text(busy)}. You earned a burrito."] if busy >= 3600 else []) + [
        "Agents don't eat. You do.", "Lunch? Your agents can wait."]
    if signed_out:  # no orders to show until DoorDash is reconnected in Devin
        return {"title": "DevinDash", "line": fit(lines[lt.tm_hour % len(lines)], LINE), "hint": SIGNED_OUT_HINT,
                "last": NO_ORDER, "note": SIGNED_OUT_NOTE, "stale": True}
    view = {"title": "DevinDash", "line": fit(lines[lt.tm_hour % len(lines)], LINE),
            "hint": HINT if recent is not None else LOAD_HINT, "stale": stale or recent is None,
            "last": order_text(cart), "note": ORDER_NOTE if first else ""}
    orders = recent_orders(recent)
    if orders:  # the real ones, newest first: all three, not only the last (Dec 4)
        view["orders"] = orders
    return view


def night_view(busy: int, usage: dict | None, now: float, local: Callable = time.localtime) -> dict:
    line1 = f"All quiet. Agents worked {busy_text(busy)} today." if busy >= 60 else "All quiet."
    line2 = ""
    resets = (usage or {}).get("resets_at")
    if (usage or {}).get("window") == "five hour" and isinstance(resets, (int, float)) and 0 < resets - now <= 12 * 3600:
        line2 = f"Claude's 5 hours reset at {clock_at(resets, now, local)}."
    return {"line1": fit(line1, LINE), "line2": fit(line2, LINE)}


def idle_board(snapshot: dict, *, now: float, local: Callable = time.localtime, hours: list[int] | None = None,
               github: dict | None = None, codex_windows: list[dict] | None = None, last_order: dict | None = None,
               meal_nudge: bool = True, started: float | None = None, v1: bool = False, food: bool = True,
               food_first: bool = True, food_signed_out: bool = False, food_recent: list | None = None,
               food_stale: bool = False) -> dict:
    """The board's "idle" field (see the board contract): the carousel's views, which one is home, and when Night may show.

    hours: agent_day.AgentDay.hours(); github: github_watch.GitHubWatch.view(); codex_windows: codex_limits.CodexLimits.view();
    last_order: last_cart(); started: when the lab started, which counts as a change for the quiet time.
    food: DevinDash is set up, so Hungry (the food page) is one of the views; without it there is no food page.
    """
    lt = local(now)
    sessions = snapshot.get("sessions") or []
    running = any(s.get("state") in BUSY for s in sessions)
    changes = [s["since"] for s in sessions if isinstance(s.get("since"), (int, float))]
    if started is not None:
        changes.append(started)
    quiet = now - max(changes) if changes else math.inf
    worked = snapshot.get("agent_time")
    busy = int((worked or {}).get("busy", 0) or 0)
    github = github if isinstance(github, dict) else {}
    views = {
        "today": today_view(worked, hours, lt) if isinstance(worked, dict) else None,
        "limits": limits_view(snapshot.get("usage"), codex_windows, now, local, snapshot.get("devin_usage")),
        "queue": _queue(github.get("queue")),
        "dam": _dam(github.get("dam")),
        "hungry": hungry_view(busy, last_order, lt, food_first, food_signed_out, food_recent, food_stale) if food else None,
    }
    order = [name for name in ORDER if views[name] and (not v1 or name in V1_PAGES)]
    if v1:  # v1: the board is the main screen at all times; swipe to Limits and Food; no Night
        return {"active": False, "order": order, "home": order[0] if order else "today",
                "clock": lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec, "night_in": -1, **views, "night": None}
    seconds = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
    meal = meal_nudge and any(a <= seconds < b for a, b in MEALS)
    filled = [name for name in order if name != "limits" or views["limits"]["groups"]]  # an empty Usage is never home
    home = "hungry" if meal and "hungry" in order else "today" if "today" in order or not filled else filled[0]
    if running:
        night_in = -1
    elif lt.tm_hour >= NIGHT_FROM or lt.tm_hour < NIGHT_UNTIL:
        night_in = 0
    else:
        night_in = int(math.ceil(max(0.0, NIGHT_AFTER - quiet)))
    return {
        "active": not running and not snapshot.get("card") and quiet >= ACTIVE_AFTER and bool(order),
        "order": order, "home": home, "clock": seconds, "night_in": night_in,
        **views, "night": night_view(busy, snapshot.get("usage"), now, local),
    }


def idle_key(idle: dict | None) -> tuple:
    """Dec 15: the normal board tick also carries new rows and the moment Refresh becomes available."""
    key = (bool(idle and idle.get("active")), (idle or {}).get("home"))
    hungry = (idle or {}).get("hungry")
    return (*key, hungry.get("orders"), hungry.get("stale"), hungry.get("hint")) if hungry else key


class IdleFeed:
    """Adds snapshot["idle"] for watch_serve, and says when the device must hear of a change nobody else sends."""

    def __init__(self, *, clock: Callable[[], float] = time.time, agent_day=None, github=None,
                 orders_file: Path | None = None, meal_nudge: bool = True, local: Callable = time.localtime,
                 v1: bool = False, first_use=None, doordash=None, food: bool = True):
        self._first_use = first_use  # food_options.FirstUse: the food page explains itself until the first use
        # food_options.DoorDashMemory (live DevinDash): the real orders Devin read replace the lab's own log of carts,
        # which holds demo and test carts (Dec 4: the page showed an order that was not yours).
        self._doordash = doordash
        self._clock, self._local = clock, local
        self._agent_day, self._github = agent_day, github
        self._orders = OrderLog(orders_file)
        self._meal_nudge = meal_nudge
        self._v1 = v1
        self._food = food  # DevinDash is set up: without it the carousel has no food page
        self._started = clock()
        self._sent: tuple | None = None

    def board(self, snapshot: dict, codex_windows: list[dict] | None) -> dict:
        hours = getattr(self._agent_day, "hours", None)
        now = self._clock()
        food = self._doordash.page(now) if self._doordash is not None else {}
        idle = idle_board(
            snapshot, now=now, local=self._local, hours=hours() if hours else None,
            github=self._github.view() if self._github is not None else None, codex_windows=codex_windows,
            last_order=self._doordash.last_cart() if self._doordash is not None else self._orders.latest(),
            meal_nudge=self._meal_nudge, started=self._started, v1=self._v1, food=self._food,
            food_first=self._first_use is None or self._first_use.first,
            food_signed_out=food.get("signed_out", False), food_recent=food.get("orders"),
            food_stale=food.get("stale", True),
        )
        if self._sent is None:  # the first hello can precede the first ticker step
            self._sent = (False, *idle_key(idle)[1:])
        return idle

    def sent(self, idle: dict | None) -> None:
        self._sent = idle_key(idle)

    def moved(self, idle: dict | None) -> bool:
        """The carousel, home page or past orders changed since the last state was sent."""
        return idle_key(idle) != self._sent if self._sent is not None else bool(idle and idle.get("active"))
