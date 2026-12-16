"""Claude Code's prompt cache on the beaver (Dec 4: "with a sound, a beep").

Claude Code keeps a chat in Anthropic's prompt cache for a while after each turn (an hour in a typical setup). Answer
inside that time and the next turn rereads the chat at a tenth of the price; answer after and it is written again at
twice the price. So while a Claude Code chat is finished or waiting on you, its row keeps a cache clock: in the last
ten minutes the row says "cache 9m" in orange, and the beaver gives one soft beep (a sound of its own, not the
"finished" chime); with five minutes left it beeps twice (Dec 5). One of each per chat per wait, one for several
chats at once, none on Mute. It beeps at the Mac too: the habit the article describes (poking idle tabs) happens there.

BEAVER_CACHE_MINUTES sets the cache time (default 60: the beaver cannot read anyone's setup).
"""
from __future__ import annotations

import os

CLAUDE = "Claude Code"
IDLE = ("finished", "waiting")  # no turn running: the cache is cooling
WARN_SECONDS = 600  # the last ten minutes
CROSSED_SECONDS = 60  # beep only right as a chat crosses into them: a restart never beeps for old ones


def cache_seconds() -> float:
    try:
        minutes = float(os.getenv("BEAVER_CACHE_MINUTES") or 60)
    except ValueError:
        minutes = 60.0
    return max(0.1, minutes) * 60  # under a minute only for the mood demo's 20 s cache (scripts/mood_demo.py)


def cache_left(session: dict, now: float, ttl: float | None = None) -> int:
    """Seconds of cache left for a Claude Code chat with no turn running; 0 for anything else or once it is cold."""
    since = session.get("since")
    if (session.get("agent") != CLAUDE or session.get("state") not in IDLE or session.get("turned") is False
            or not isinstance(since, (int, float))):
        return 0
    return max(0, int(since + (cache_seconds() if ttl is None else ttl) - now))


def warn_seconds(ttl: float | None = None) -> int:
    """The orange, beeping part: the last ten minutes, or the last half of a shorter cache (5 minutes: 2.5)."""
    return int(min(WARN_SECONDS, (cache_seconds() if ttl is None else ttl) / 2))


class CacheBeep:
    def __init__(self, ttl: float | None = None):
        self._ttl = cache_seconds() if ttl is None else ttl
        self._levels = (warn_seconds(self._ttl), warn_seconds(self._ttl) / 2)  # one beep at 10 minutes, two at 5
        self.count = 0   # sent with every board: the beaver beeps once when it goes up
        self.count2 = 0  # ... and twice when this one goes up
        self._warned: tuple[set, set] = (set(), set())

    def tick(self, sessions: list[dict], now: float, muted: bool) -> bool:
        """True when the beaver should beep now (a count went up)."""
        due = [False, False]
        current = set()
        for s in sessions:
            key = (str(s.get("id")), s.get("since"))
            current.add(key)
            left = cache_left(s, now, self._ttl)
            for i, level in enumerate(self._levels):
                if 0 < left <= level and key not in self._warned[i]:
                    self._warned[i].add(key)  # once per chat per wait: a new turn gives a new since
                    due[i] |= left > level - min(CROSSED_SECONDS, level / 2)
        for warned in self._warned:
            warned &= current
        if muted or not any(due):
            return False
        if due[1]:
            self.count2 += 1  # the five-minute mark wins when both come at once
        else:
            self.count += 1
        return True
