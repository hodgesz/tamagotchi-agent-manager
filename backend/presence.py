"""Whether you are at the Mac: seconds since the last keyboard or mouse input (macOS HIDIdleTime, read-only)."""
from __future__ import annotations

import re
import subprocess

_IDLE = re.compile(r'"HIDIdleTime" = (\d+)')


def mac_idle_seconds() -> float | None:
    """Seconds since you last touched the keyboard or mouse, or None when macOS does not say."""
    try:
        out = subprocess.run(["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4"],
                             capture_output=True, text=True, timeout=1).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = _IDLE.search(out)
    return int(found.group(1)) / 1e9 if found else None


_LOCKED = re.compile(r'"IOConsoleLocked" = (Yes|No)')


def mac_locked() -> bool | None:
    """Whether the Mac's screen is locked (the login window's IOConsoleLocked, read-only), or None when macOS does
    not say. The beaver sleeps after BEAVER_AWAY_MINUTES of it (beaver_mood.py)."""
    try:
        out = subprocess.run(["/usr/sbin/ioreg", "-n", "Root", "-d", "1"], capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = _LOCKED.search(out)
    return found.group(1) == "Yes" if found else None
