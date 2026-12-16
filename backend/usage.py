"""Claude plan usage on the beaver, with no other app (Dec 4: it ships in the Busy Beaver repo).

claude_usage_bridge.mjs, copied from the Coding Agents Monitor (github.com/saharmor/coding-agents-monitor), asks
Claude's usage endpoint with Claude Code's own login and writes ~/.busy-beaver/claude-status.json (BEAVER_HOME); the
backend runs it every few minutes and this module only reads the file.
Like the monitor, the five-hour window is the main reading, with the weekly one when no five-hour limit is reported.
Since the monitor's September version the file also carries the Fable model's own weekly limit (fableWeekly).
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

STALE_SECONDS = 15 * 60
WARN_AT = (80, 95)
_WINDOWS = {"fiveHour": "five hour", "sevenDay": "weekly"}
WEEK_SECONDS = 7 * 24 * 3600
DAILY_ALLOWANCE = 100 / 7  # one day's share of a weekly quota, in percentage points


def pace_tone(used: float, resets_at: float | None, now: float) -> str:
    """The monitor's WeeklyPace: weekly use against the share of the week already gone, so 90% with an hour to the
    reset is fine. 'good' at or under pace, 'ahead' up to one day's allowance over, 'over' beyond; 'dim' unknown."""
    if resets_at is None:
        return "dim"
    remaining = resets_at - now
    if not 0 < remaining <= WEEK_SECONDS:
        return "dim"
    difference = used - (WEEK_SECONDS - remaining) / WEEK_SECONDS * 100
    return "good" if difference <= 1e-6 else "ahead" if difference <= DAILY_ALLOWANCE + 1e-6 else "over"


def window_tone(used: float) -> str:
    """The monitor's five-hour colors: orange from 70%, red from 90%."""
    return "over" if used >= 90 else "ahead" if used >= 70 else "normal"


def _until(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    hours, minutes = divmod(minutes, 60)
    if hours >= 24:
        return f"{hours // 24} day{'s' if hours // 24 != 1 else ''}"
    if hours:
        return f"{hours} hour{'s' if hours != 1 else ''}" + (f" {minutes} minutes" if minutes else "")
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def codex_usage(windows: list[dict] | None, now: float) -> dict | None:
    """Codex in the usage bar, from the live account reading (codex_limits.CodexLimits.view): the five-hour window
    with the monitor's thresholds, the weekly one by pace. Only the windows the account reports."""
    if not windows:
        return None
    items = [{"label": w["label"], "pct": int(round(w["used"])),
              "tone": pace_tone(w["used"], w["resets_at"], now) if w["label"] == "wk" else window_tone(w["used"])}
             for w in windows]
    return {"items": items, "stale": False}


BEAVER_HOME = Path(os.getenv("BEAVER_HOME") or Path.home() / ".busy-beaver")  # the bridge reads the same variable
CLAUDE_STATUS = BEAVER_HOME / "claude-status.json"
CLAUDE_BRIDGE = Path(__file__).with_name("claude_usage_bridge.mjs")


class UsageMonitor:
    def __init__(self, path: Path | None = CLAUDE_STATUS,
                 clock: Callable[[], float] = time.time):
        self._path = path
        self._clock = clock
        self._stamp: int | None = None
        self._reading: dict | None = None
        self._warned: set[tuple] = set()

    def view(self) -> dict | None:
        """{'window', 'used', 'resets_in', 'week', 'fable', 'fable_resets_in', 'resets_at', 'week_resets_at',
        'fable_resets_at', 'stale', 'tones'}, or None with no reading."""
        r = self._read()
        if r is None:
            return None
        now = self._clock()
        weekly = r["window"] == "weekly"
        return {
            "window": r["window"], "used": r["used"], "week": r["week"], "fable": r["fable"],
            "resets_in": _until(r["resets_at"] - now) if r["resets_at"] else "",
            "fable_resets_in": _until(r["fable_resets_at"] - now) if r["fable_resets_at"] else "",
            # The same resets as epoch seconds (None when not reported), for clock times on the idle screens.
            "resets_at": r["resets_at"], "week_resets_at": r["week_resets_at"], "fable_resets_at": r["fable_resets_at"],
            "stale": now - r["updated"] > STALE_SECONDS,
            # Colors as the monitor picks them (see pace_tone and window_tone).
            "tones": {
                "used": pace_tone(r["used"], r["resets_at"], now) if weekly else window_tone(r["used"]),
                "week": pace_tone(r["week"], r["week_resets_at"], now) if r["week"] is not None else "dim",
                "fable": pace_tone(r["fable"], r["fable_resets_at"], now) if r["fable"] is not None else "dim",
            },
        }

    def changed(self) -> bool:
        """True once each time the monitor writes a new reading."""
        try:
            stamp = self._path.stat().st_mtime_ns if self._path else None
        except OSError:
            stamp = None
        if stamp == self._stamp:
            return False
        self._stamp = stamp
        self._reading = None
        return True

    def warnings(self) -> list[str]:
        """Spoken lines for each threshold crossed in the current window, once per window."""
        r = self._read()
        view = self.view()
        if r is None or view is None or view["stale"]:
            return []
        lines = []
        limits = [(r["window"], r["used"], r["resets_at"], view["resets_in"], "Claude usage is at {} percent of the {} limit.")]
        if r["fable"] is not None:
            limits.append(("fable", r["fable"], r["fable_resets_at"], view["fable_resets_in"], "Fable usage is at {} percent of its weekly limit."))
        for name, used, resets_at, resets_in, text in limits:
            # The monitor's resetsAt moves by a few seconds on every write: key the window by the hour it resets in,
            # or the same warning is said again each time the file changes.
            window = round(resets_at / 3600) if resets_at else None
            crossed = [level for level in WARN_AT if used >= level and (name, window, level) not in self._warned]
            if not crossed:
                continue
            self._warned.update((name, window, level) for level in crossed)
            when = f" It resets in {resets_in}." if resets_in else ""
            lines.append(text.format(used, r["window"]) + when)
        return lines

    def _read(self) -> dict | None:
        if self._reading is not None or self._path is None:
            return self._reading
        try:
            data = json.loads(self._path.read_text())
            stat_time = self._path.stat().st_mtime
        except (OSError, ValueError):
            return None
        for key in ("fiveHour", "sevenDay"):
            block = data.get(key)
            if isinstance(block, dict) and isinstance(block.get("usedPercent"), (int, float)):
                week = data.get("sevenDay") if key == "fiveHour" else None
                updated = data.get("updatedAt")
                try:
                    updated_at = datetime.fromisoformat(updated.replace("Z", "+00:00")).timestamp()
                except (AttributeError, ValueError):
                    updated_at = stat_time
                resets = block.get("resetsAt")
                fable = data.get("fableWeekly")
                fable = fable if isinstance(fable, dict) and isinstance(fable.get("usedPercent"), (int, float)) else None
                fable_resets = fable.get("resetsAt") if fable else None
                self._reading = {
                    "fable": int(round(fable["usedPercent"])) if fable else None,
                    "fable_resets_at": float(fable_resets) if isinstance(fable_resets, (int, float)) else None,
                    "window": _WINDOWS[key], "used": int(round(block["usedPercent"])),
                    "resets_at": float(resets) if isinstance(resets, (int, float)) else None,
                    "week": int(round(week["usedPercent"])) if isinstance(week, dict) and isinstance(week.get("usedPercent"), (int, float)) else None,
                    "week_resets_at": float(week["resetsAt"]) if isinstance(week, dict) and isinstance(week.get("resetsAt"), (int, float)) else None,
                    "updated": updated_at,
                }
                return self._reading
        return None


def device_usage(view: dict | None) -> str:
    """The idle caption on the device: 'Claude 20% of 5h, resets in 3 hours. Fable 79% of the week'."""
    if not view:
        return ""
    short = {"five hour": "5h", "weekly": "the week"}[view["window"]]
    stale = " (old)" if view["stale"] else ""
    when = f", resets in {view['resets_in']}" if view["resets_in"] else ""
    fable = f". Fable {view['fable']}% of the week" if view.get("fable") is not None else ""
    return f"Claude {view['used']}% of {short}{when}{fable}{stale}"



RESET_FROM = 40   # a limit used at least this much...
RESET_TO = 10     # ...that drops to this or below has reset: worth good news
RESET_LINES = (
    "Good news: {name} is back to full. Time to build.",
    "{name} just reset. The beaver is ready when you are.",
    "Fresh tokens: {name} just reset. Let's go.",
)


class ResetWatch:
    """Says once when a limit that was well used comes back (v1: "let us know when our tokens reset").

    `lines(windows)` takes [(key, spoken name, percent used)] each tick and returns the lines to say."""

    def __init__(self):
        self._used: dict[str, int] = {}
        self._said = 0

    def lines(self, windows: list[tuple[str, str, int | None]]) -> list[str]:
        out = []
        for key, name, used in windows:
            if used is None:
                continue
            before = self._used.get(key)
            self._used[key] = used
            if before is not None and before >= RESET_FROM and used <= RESET_TO:
                out.append(RESET_LINES[self._said % len(RESET_LINES)].format(name=name))
                self._said += 1
        return out


def reset_windows(claude_view: dict | None, codex_windows: list[dict] | None) -> list[tuple[str, str, int | None]]:
    """The limits ResetWatch follows: Claude's five-hour and weekly windows and Fable, and Codex's two windows."""
    out: list[tuple[str, str, int | None]] = []
    if claude_view and not claude_view.get("stale"):
        if claude_view.get("window") == "five hour":
            out.append(("claude-5h", "Claude's five-hour limit", claude_view.get("used")))
            out.append(("claude-week", "Claude's weekly limit", claude_view.get("week")))
        else:
            out.append(("claude-week", "Claude's weekly limit", claude_view.get("used")))
        out.append(("claude-fable", "Claude's Fable limit", claude_view.get("fable")))
    for w in codex_windows or []:
        name = {"5h": "Codex's five-hour limit", "wk": "Codex's weekly limit"}.get(w.get("label"))
        if name:
            out.append((f"codex-{w['label']}", name, int(round(w["used"]))))
    return out
