"""Devin usage on the beaver: what this month's Devin sessions used, read from the sessions API (Dec 4).

Devin's API has no plan size or reset date for self-serve plans (docs.devin.ai, Dec 4). Each session carries
acus_consumed (ACUs) and, on the Teams plan, on_demand_usage (dollars spent past the quota). So the beaver adds up this
month's share of every session and shows ACUs, or dollars when that is all the org reports.

DEVIN_LIMIT, optional, is the plan's monthly size in the same unit: "250" for ACUs, "$100" for dollars. With it the row
gets a percent and a bar; without it, just the amount.

A session's numbers are for its whole life, so a session started before this month counts what it added since the
last reading before the month began (kept in ~/.busy-beaver/devin-usage.json). Until there is such a reading (the
first month the beaver runs), its whole total counts. Months start at midnight Pacific, Devin's day boundary.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from usage import BEAVER_HOME

log = logging.getLogger("beaver.devin_usage")

REFRESH_SECONDS = 600.0  # every 10 minutes: one list of the org's sessions
STALE_SECONDS = 45 * 60
MAX_PAGES = 20  # 100 sessions a page
PACIFIC = timezone(timedelta(hours=-8))  # Devin's billing day starts at midnight PST (08:00 UTC)


def month_bounds(now: float) -> tuple[str, float, float]:
    """This month's key, its start and the next month's start, in Devin's billing time."""
    t = datetime.fromtimestamp(now, PACIFIC)
    start = t.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = (start + timedelta(days=32)).replace(day=1)
    return start.strftime("%Y-%m"), start.timestamp(), nxt.timestamp()


def parse_limit(raw: str | None) -> tuple[float, str] | None:
    """DEVIN_LIMIT: "250" is 250 ACUs, "$100" is 100 dollars. Anything else: no limit."""
    text = (raw or "").strip().replace(",", "")
    unit = "usd" if text.startswith("$") else "acu"
    try:
        value = float(text.lstrip("$"))
    except ValueError:
        return None
    return (value, unit) if value > 0 else None


def _number(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) and value > 0 else 0.0


def month_usage(sessions: list[dict], state: dict, now: float) -> tuple[dict, dict]:
    """(used, new state): used = {"acu": ..., "usd": ...} for this month. sessions are the API's raw items."""
    key, start, _ = month_bounds(now)
    if state.get("month") != key:  # a new month: the last reading of the old one is where this one starts
        state = {"month": key, "baseline": state.get("last") or {}, "last": {}}
    baseline = state.get("baseline") or {}
    used = {"acu": 0.0, "usd": 0.0}
    last = {}
    for s in sessions:
        sid = s.get("session_id")
        if not isinstance(sid, str):
            continue
        total = {"acu": _number(s.get("acus_consumed")), "usd": _number(s.get("on_demand_usage"))}
        last[sid] = total
        updated = s.get("updated_at")
        if not isinstance(updated, (int, float)) or updated < start:
            continue  # nothing happened in it this month
        before = baseline.get(sid) or {}
        for unit in used:
            used[unit] += max(0.0, total[unit] - _number(before.get(unit)))
    return used, {**state, "last": last}


class DevinUsage:
    def __init__(self, client, *, path: Path | None = BEAVER_HOME / "devin-usage.json",
                 limit: str | None = None, clock: Callable[[], float] = time.time):
        self._client = client
        self._path = path
        self._limit = parse_limit(limit if limit is not None else os.getenv("DEVIN_LIMIT"))
        self._clock = clock
        self._used: dict | None = None
        self._read_at: float | None = None

    def _load(self) -> dict:
        try:
            data = json.loads(self._path.read_text()) if self._path else {}
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, state: dict) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state))
            tmp.chmod(0o600)  # private, like the bridge's files
            tmp.replace(self._path)
        except OSError:
            log.warning("could not save Devin usage state")

    async def _sessions(self) -> list[dict]:
        """Every session of the org, raw (the client's SessionInfo drops the usage fields)."""
        org = getattr(self._client, "_org", None)
        path = f"/v3/organizations/{org}/sessions"
        items, after = [], None
        for _ in range(MAX_PAGES):
            want = {"first": 100, **({"after": after} if after else {})}
            if getattr(self._client, "_qs_style", None) == "qs":
                data = await self._client._get(path, {"qs": json.dumps(want)})
            else:
                data = await self._client._get(path, want)
            items.extend(i for i in data.get("items", []) if isinstance(i, dict))
            after = data.get("end_cursor")
            if not data.get("has_next_page") or not after:
                return items
        # More sessions than it reads: an undercount would look fresh, so keep the last reading (Codex, Dec 4).
        raise RuntimeError(f"more than {MAX_PAGES * 100} Devin sessions: usage left as it was")

    async def refresh(self) -> bool:
        """One reading. True when the numbers changed."""
        now = self._clock()
        used, state = month_usage(await self._sessions(), self._load(), now)
        self._save(state)
        changed = used != self._used
        self._used, self._read_at = used, now
        return changed

    async def run(self, changed: Callable[[], Awaitable[None]]) -> None:
        while True:
            try:
                if await self.refresh():
                    await changed()
            except Exception as exc:
                log.warning("could not read Devin usage (%s)", type(exc).__name__)
            await asyncio.sleep(REFRESH_SECONDS)

    def view(self) -> dict | None:
        """{"used", "unit", "limit", "resets_at", "stale"} or None before the first reading."""
        if self._used is None or self._read_at is None:
            return None
        now = self._clock()
        _, _, resets_at = month_bounds(now)
        if self._limit:
            limit, unit = self._limit
        else:  # ACUs when the org reports them; dollars when that is all it reports (Teams on-demand)
            limit, unit = None, "acu" if self._used["acu"] > 0 or self._used["usd"] == 0 else "usd"
        return {"used": round(self._used[unit], 2), "unit": unit, "limit": limit, "resets_at": resets_at,
                "stale": now - self._read_at > STALE_SECONDS}
