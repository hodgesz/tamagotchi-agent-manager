"""The Fed bar fills with new agent tokens and drains while the agents are idle."""
from __future__ import annotations

import json
import logging
import math
import os
import time
from datetime import date, timedelta
from pathlib import Path
from statistics import median

SEGMENTS = 8
DAYS = 14
DEFAULT_GOAL = 8_000_000  # a measured day on this Mac (Dec 15, new tokens counted once per message): 1M a segment
MIN_GOAL = 1_000_000
FIRST_DRAIN = 10 * 60
NEXT_DRAIN = 15 * 60
BURST_INTERVAL = 60 * 60


def _goal(history: list[int]) -> int:
    try:
        override = int(os.getenv("BEAVER_FED_GOAL") or 0)
        if override > 0:
            return override
    except ValueError:
        pass
    active = [total for total in history if total > 0]
    return max(MIN_GOAL, int(median(active))) if len(active) >= 3 else DEFAULT_GOAL


def friendly_step(goal: int) -> int:
    """Nearest legible segment size, including the next power of ten."""
    raw = max(1, goal / SEGMENTS)
    scale = 10 ** int(math.log10(raw))
    choices = (int(scale * n) for n in (1, 2, 2.5, 5, 10))
    return min(choices, key=lambda n: abs(n - raw))


def _label(step: int) -> str:
    for size, suffix in ((10**9, "B"), (10**6, "M"), (10**3, "K")):
        if step >= size:
            return f"{step / size:g}{suffix}"
    return str(step)


class Fed:
    def __init__(self, path: Path | None = None):
        self._path = path
        self._days: dict[str, int] = {}
        self._day: str | None = None
        self.goal = _goal([])
        self.step = friendly_step(self.goal)
        self.burst = 0
        self._level = 0  # Keep partial steps in tokens so small replies add up (Dec 15).
        self._counted = 0
        self._drain_at = 0.0
        self._lit_at: list[float | None] = [None] * SEGMENTS
        if path is not None:
            self._load(path)

    @property
    def lit(self) -> int:
        return self._level // self.step

    def _load(self, path: Path) -> None:
        try:
            saved = json.loads(path.read_text())
            if not isinstance(saved, dict):
                return
            # Older files have only daily totals. The first reading fills the bar once (Dec 15).
            days = saved.get("days", saved)
            if isinstance(days, dict):
                self._days = {day: n for day, n in days.items() if type(n) is int and n >= 0}
            level, step, counted = saved["level"], saved["step"], saved["counted"]
            drain_at, lit_at = saved["drain_at"], saved["lit_at"]
            if (type(step) is int and step > 0 and type(level) is int and 0 <= level <= SEGMENTS * step
                    and type(counted) is int and counted >= 0 and math.isfinite(drain_at)
                    and isinstance(lit_at, list) and len(lit_at) == SEGMENTS
                    and all(t is None or math.isfinite(t) for t in lit_at)):
                self._level, self.step, self._counted = level, step, counted
                self._drain_at, self._lit_at = drain_at, lit_at
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            pass

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"days": self._days, "level": self._level, "step": self.step,
                                       "counted": self._counted, "drain_at": self._drain_at,
                                       "lit_at": self._lit_at}, sort_keys=True))
            tmp.replace(self._path)
        except OSError as exc:
            logging.getLogger("beaver.watch").warning("could not save Fed state (%s)", type(exc).__name__)

    def drain_due(self, now: float) -> bool:
        return self.lit > 0 and now >= self._drain_at

    def update(self, tokens: int, now: float | None = None) -> bool:
        """Record the whole day so far. Return true when the board needs redrawing."""
        now = time.time() if now is None else now
        today = date.fromtimestamp(now)
        day = today.isoformat()
        old_lit, old_step = self.lit, self.step
        if day != self._day:
            if day != max(self._days, default=None):
                self._counted = 0
            # Learn from completed days only. A new scale keeps the same level at midnight (Dec 15).
            first = (today - timedelta(days=DAYS - 1)).isoformat()
            self._days = {d: n for d, n in self._days.items() if first <= d < day}
            self.goal = _goal(list(self._days.values()))
            step = friendly_step(self.goal)
            self._level = self._level * step // self.step
            self.step = step

        # Catch up after sleep or a restart before crediting new tokens (Dec 15).
        while self.drain_due(now):
            # A segment's time is when it was last lit: a drained one counts from the moment it went out, so "not
            # lit in the last hour" means dark for an hour, not lit up over an hour ago (review, Dec 15).
            self._lit_at[self.lit - 1] = self._drain_at
            self._level -= self.step
            self._drain_at += NEXT_DRAIN

        tokens = max(0, tokens)
        # A missing log can return. Count its tokens only once (Dec 15).
        if tokens > self._counted:
            before_fill = self.lit
            self._level = min(SEGMENTS * self.step, self._level + tokens - self._counted)
            self._counted = tokens
            self._drain_at = now + FIRST_DRAIN
            # Only a visible rise celebrates, but even a quiet refill restarts the hour (Dec 15).
            last_lit = self._lit_at[before_fill:self.lit]  # every segment this reading lights, drained ones too
            if self._day == day and any(t is None or now - t >= BURST_INTERVAL for t in last_lit):
                self.burst += 1
            self._lit_at[before_fill:self.lit] = [now] * (self.lit - before_fill)

        self._day = day
        changed = (self.lit, self.step) != (old_lit, old_step)
        if self._days.get(day) != tokens or changed:
            self._days[day] = tokens
            self._save()
        return changed

    def view(self) -> dict:
        return {"lit": self.lit, "of": SEGMENTS, "step": _label(self.step)}
