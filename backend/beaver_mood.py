"""The beaver's mood is your queue (Dec 15): a Tamagotchi layer with no chores of its own.

Its needs are your agents' needs. The Fed bar tracks tokens independently of the mood, which comes from the worst
session that needs you (waiting on you, or in error):

  perked   it just started waiting
  hungry   it has waited BEAVER_HUNGRY_MINUTES (20)
  panic    its prompt cache is in its last minutes: the orange countdown and the beep (cache_watch.py)
  fainted  its cache ran out while you were awake: flat on its back until you answer or the session ends

With nothing waiting it is busy (agents working) or resting. Asleep wins over all of them: in quiet hours
(BEAVER_QUIET_HOURS, "22-8") or with the Mac locked BEAVER_AWAY_MINUTES (10). Asleep is silent, and a cache that runs
out then, or while the Mac itself sleeps, costs nothing. On waking it goes straight to perked with whatever waits,
never to fainted.

Sessions with no cache clock (Codex, Devin) stop at hungry. A waiting session that goes back to work was answered,
from the beaver or at the Mac alike: one chomp, and one log on the dam if its cache was still warm. A cache that runs
out on a waiting session knocks three logs off, never below zero. The dam survives a restart (watch_serve saves it).

Lunch is not a mood and never touches the dam: the big face has a Lunch row into DevinDash's own flow, and after a real
order the beaver holds a takeout bag with the arrival window until it passes or you tap the bag away.
"""
from __future__ import annotations

import os
import re
import time
from collections.abc import Callable

from cache_watch import CLAUDE, cache_left, cache_seconds, warn_seconds
from fed import Fed

NEEDING = ("waiting", "error")
RANK = {"perked": 1, "hungry": 2, "panic": 3, "fainted": 4}
EXPIRY_LOGS = 3
# The wall clock ran this much further than the monotonic one since the last look: the Mac was asleep (macOS stops
# the monotonic clock while it sleeps), and this service with it.
SLEPT_SECONDS = 30.0
BAG_SECONDS = 3600.0  # an arrival Devin did not put in minutes: the bag stays an hour
_ETA = re.compile(r"(\d+)(?:\s*(?:-|\u2013|to)\s*(\d+))?\s*min", re.IGNORECASE)
_HOURS = re.compile(r"(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours)\b", re.IGNORECASE)
REORDER_SECONDS = 300.0  # the same order seen again (a second look at its result): not a new bag


def _minutes(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name) or default)) * 60
    except ValueError:
        return default * 60


def hungry_seconds() -> float:
    return _minutes("BEAVER_HUNGRY_MINUTES", 20)


def away_seconds() -> float:
    return _minutes("BEAVER_AWAY_MINUTES", 10)


def quiet_hours() -> tuple[int, int] | None:
    """BEAVER_QUIET_HOURS as minutes after midnight, start and end ("22-8", "22:30-7:15"); None when off."""
    raw = (os.getenv("BEAVER_QUIET_HOURS") if os.getenv("BEAVER_QUIET_HOURS") is not None else "22-8").strip()
    if raw.lower() in ("", "off", "none"):
        return None
    try:
        start, end = (part.strip().split(":") for part in raw.split("-"))
        return int(start[0]) * 60 + int(start[1] if len(start) > 1 else 0), int(end[0]) * 60 + int(end[1] if len(end) > 1 else 0)
    except ValueError:
        return None


def in_quiet_hours(hours: tuple[int, int] | None, minute_of_day: int) -> bool:
    if hours is None or hours[0] == hours[1]:
        return False
    start, end = hours
    return start <= minute_of_day < end if start < end else minute_of_day >= start or minute_of_day < end


def clock_text(at: float, local: Callable[[float], time.struct_time] = time.localtime) -> str:
    t = local(at)
    return f"{t.tm_hour % 12 or 12}:{t.tm_min:02d}"


def bag_for(eta: str, at: float, local: Callable[[float], time.struct_time] = time.localtime) -> dict:
    """DevinDash's arrival ("30-40 min") as the bag's window on the clock ("1:30-1:40"), held until its end."""
    hours = _HOURS.search(eta or "")
    found = _ETA.search(eta or "")
    if hours:  # "1 hour 15 minutes": the hours plus any minutes after them
        rest = _ETA.search(eta[hours.end():])
        low = high = int(float(hours.group(1)) * 3600) + (int(rest.group(1)) * 60 if rest else 0)
    elif found:
        low = int(found.group(1)) * 60
        high = int(found.group(2) or found.group(1)) * 60
    else:
        return {"at": at, "until": at + BAG_SECONDS, "eta": "On its way"}
    window = clock_text(at + low, local) if low == high else f"{clock_text(at + low, local)}-{clock_text(at + high, local)}"
    return {"at": at, "until": at + max(low, high), "eta": window}


def meals() -> list[tuple[str, int, int]]:
    """BEAVER_MEALS: when the Lunch row recommends a meal, as minutes after midnight ("11:30-14:00,17:30-21:00": the
    first window is lunch, the second dinner)."""
    raw = os.getenv("BEAVER_MEALS") or "11:30-14:00,17:30-21:00"
    out = []
    for name, part in zip(("Lunch", "Dinner"), raw.split(",")):
        try:
            start, end = (t.strip().split(":") for t in part.split("-"))
            out.append((name, int(start[0]) * 60 + int(start[1] if len(start) > 1 else 0),
                        int(end[0]) * 60 + int(end[1] if len(end) > 1 else 0)))
        except ValueError:
            continue
    return out


def lunch_label(local: time.struct_time, usual: str) -> str:
    """The Lunch row's words (Dec 15): at mealtimes a recommendation with your usual place ("Lunch? Demo Roast"),
    and no row at other times, so the beaver and the rest of the screen take the room (Sahar, Dec 15). Words only:
    never a sound, never an animation."""
    minute = local.tm_hour * 60 + local.tm_min
    for name, start, end in meals():
        if start <= minute < end:
            return f"{name}? {usual}" if usual else f"{name}? Order your usual"
    return ""


def has_clock(session: dict) -> bool:
    """Claude Code keeps a prompt cache that cools while it waits; Codex and Devin have no clock the beaver can read."""
    return session.get("agent") == CLAUDE and session.get("turned") is not False


def answered(prev: dict, s: dict) -> bool:
    """A waiting session that went back to work. Codex reports only from its files, read every few seconds: a quick
    answered turn can start and finish between two reads, so a new finished turn after a wait is an answer too."""
    if prev["state"] != "waiting":
        return False
    return s["state"] == "working" or (s["state"] == "finished" and s.get("agent") == "Codex" and s["since"] != prev["since"])


class BeaverMood:
    def __init__(self, clock: Callable[[], float] = time.time, *, quiet: tuple[int, int] | None = None,
                 local_time: Callable[[float], time.struct_time] = time.localtime,
                 mono: Callable[[], float] = time.monotonic):
        """`quiet` (quiet_hours()) comes from main only, as does the lock (note_lock): tests and stand-in services
        never fall asleep at night unless they ask to."""
        self._clock = clock
        self._quiet = quiet
        self._local = local_time
        self._mono = mono
        self.dam = 0
        self.chomp = 0  # the device chomps when this goes up
        self._seen: dict[str, dict] = {}  # each session as last looked at: state, since, cache deadline, warm
        self._seen_at: tuple[float, float] | None = None  # (wall, monotonic) of the last look
        self._fainted: set[tuple[str, float]] = set()  # waits whose cache ran out while you were awake
        self._woken: dict[tuple[str, float], int] = {}  # waits that were there on waking: their cache seconds then
        self._woke_at = 0.0
        self._asleep = ""  # why it sleeps ("Quiet hours", "Mac locked"), or "" awake
        self._locked_since: float | None = None
        self._mood = ""
        self.lunch: str | bool = False  # the Lunch row's words, set by the service when DevinDash runs (Dec 15)
        self.bag: dict | None = None  # a real order on its way: {"at", "until", "eta"}
        self._placed_at: float | None = None

    @property
    def asleep(self) -> bool:
        """Asleep as last looked at: no sound then (watch_serve silences speech and the cache beep)."""
        return bool(self._asleep)

    def export(self) -> dict:
        return {"dam": self.dam, "bag": self.bag}

    def restore(self, saved: object) -> None:
        if not isinstance(saved, dict):
            return
        if isinstance(saved.get("dam"), int):
            self.dam = max(0, saved["dam"])
        bag = saved.get("bag")
        if isinstance(bag, dict) and isinstance(bag.get("until"), (int, float)) and isinstance(bag.get("eta"), str):
            self.bag = bag

    def hold_bag(self, eta: str, now: float | None = None, revised: bool = False) -> bool:
        """A real order was placed (never a dry run): the beaver holds the takeout bag until it should have arrived.
        `revised`: Devin gave the same order a new arrival, counted from now. The same placement seen again within a
        few minutes (its result shown once more) is not a new bag, and never brings back one you put down.
        True when the bag changed."""
        now = self._clock() if now is None else now
        if revised:
            if self.bag is None:
                return False
            self.bag = {**bag_for(eta, now, self._local), "at": self.bag["at"]}
            return True
        if self._placed_at is not None and now - self._placed_at < REORDER_SECONDS:
            return False
        self._placed_at = now
        self.bag = bag_for(eta, now, self._local)
        return True

    def drop_bag(self) -> None:
        self.bag = None

    def note_lock(self, locked: bool | None, now: float | None = None) -> None:
        """The Mac's screen lock, read off the event loop by the service's ticker (presence.mac_locked)."""
        now = self._clock() if now is None else now
        if locked:
            self._locked_since = self._locked_since if self._locked_since is not None else now
        elif locked is False:
            self._locked_since = None

    def _sleep_reason(self, now: float) -> str:
        local = self._local(now)
        if in_quiet_hours(self._quiet, local.tm_hour * 60 + local.tm_min):
            return "Quiet hours"
        if self._locked_since is not None and now - self._locked_since >= away_seconds():
            return "Mac locked"
        return ""

    def observe(self, sessions: list[dict], now: float | None = None, mono: float | None = None) -> bool:
        """Look at the sessions (every one on the board; hidden rows are not there: Hide ends a wait for the beaver).
        Counts answers and cache deaths since the last look. True when what the beaver shows changed."""
        now = self._clock() if now is None else now
        mono = self._mono() if mono is None else mono
        slept = self._seen_at is not None and (now - self._seen_at[0]) - (mono - self._seen_at[1]) > SLEPT_SECONDS
        reason = self._sleep_reason(now)
        changed = reason != self._asleep
        if (self._asleep and not reason) or (slept and not reason):  # woke up, or the Mac slept and this service too
            self._woke_at = now
            for s in sessions:
                if s["state"] in NEEDING:
                    key = (s["id"], s["since"])
                    self._woken[key] = cache_left(s, now) if has_clock(s) else 0
                    self._fainted.discard(key)  # straight to perked, never to fainted
        forgive = bool(reason) or slept  # a cache that ran out in the beaver's sleep, or the Mac's, costs nothing
        self._asleep = reason
        ttl = cache_seconds()
        seen: dict[str, dict] = {}
        for s in sessions:
            sid, key = s["id"], (s["id"], s["since"])
            prev = self._seen.get(sid)
            warm_before = prev is not None and prev["warm"]
            if prev is not None and prev["state"] == "waiting" and prev["deadline"] is not None and warm_before \
                    and prev["deadline"] <= now:
                warm_before = False  # its cache ran out since the last look, answered since or not
                if not forgive:
                    self.dam = max(0, self.dam - EXPIRY_LOGS)
                    changed = True
                    if s["state"] == "waiting" and s["since"] == prev["since"]:
                        self._fainted.add(key)
            if prev is not None and answered(prev, s):
                self.chomp += 1  # answered, from the beaver or at the Mac
                self.dam += 1 if warm_before else 0
                changed = True
            deadline = s["since"] + ttl if s["state"] == "waiting" and has_clock(s) else None
            if prev is not None and prev["since"] == s["since"] and prev["state"] == s["state"]:
                warm = prev["warm"] and warm_before if prev["deadline"] is not None else True
            else:
                warm = deadline is None or now < deadline  # a new wait, or one first seen (a restart): as it is now
            seen[sid] = {"state": s["state"], "since": s["since"], "deadline": deadline,
                         "warm": warm and key not in self._fainted}
        self._seen, self._seen_at = seen, (now, mono)
        current = {(s["id"], s["since"]) for s in sessions}
        self._fainted &= current
        self._woken = {key: left for key, left in self._woken.items() if key in current}
        if self.bag is not None and now >= self.bag["until"]:
            self.bag, changed = None, True  # it should have arrived: the beaver puts the bag down
        mood = self.view(sessions, now)["mood"]
        if mood != self._mood:
            self._mood, changed = mood, True
        return changed

    def _level(self, s: dict, now: float) -> str:
        key = (s["id"], s["since"])
        if key in self._fainted:
            return "fainted"
        woken = key in self._woken
        # A wait that was already in its last minutes on waking stays perked: panic only once it crosses after.
        crossed = not woken or self._woken[key] > warn_seconds()
        if s["state"] == "waiting" and has_clock(s) and crossed and 0 < cache_left(s, now) <= warn_seconds():
            return "panic"
        start = max(s["since"], self._woke_at) if woken else s["since"]
        return "hungry" if now - start >= hungry_seconds() else "perked"

    def view(self, sessions: list[dict], now: float | None = None, *, fed: Fed | None = None) -> dict:
        """The board's `beaver` object (busy-beaver-notes/mood/CONTRACT.md). Read-only: observe() counts."""
        now = self._clock() if now is None else now
        needing = [s for s in sessions if s["state"] in NEEDING]
        working = sum(s["state"] == "working" for s in sessions)
        if self._asleep:
            mood, line = "asleep", self._asleep
        elif needing:
            mood = max((self._level(s, now) for s in needing), key=RANK.__getitem__)
            line = f"{len(needing)} need{'s' if len(needing) == 1 else ''} you"
        elif working:
            mood, line = "busy", f"{working} working"
        else:
            mood = "resting"
            line = "All done" if any(s["state"] == "finished" for s in sessions) else "All quiet"
        view = {"mood": mood, "chomp": self.chomp, "dam": self.dam, "line": line}
        if fed is not None:
            view.update(fed=fed.view(), fed_burst=fed.burst)
        if self.lunch:
            view["lunch"] = self.lunch  # the row's words ("Lunch? Demo Roast"), or true from an older caller
        if self.bag is not None and now < self.bag["until"]:
            view["bag"] = {"eta": self.bag["eta"]}
        return view
