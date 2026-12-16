"""Codex's own usage limits, read live the way the Coding Agents Monitor does (CodexAccountReader.swift).

It starts `codex app-server`, says initialize / initialized, asks `account/rateLimits/read` and reads the "codex"
bucket. Windows are told apart by their length, not their position: 300 minutes is the five-hour window, 10,080
minutes the weekly one; a window the account does not report is not shown. Like the monitor, a reading older than
two minutes, or one whose window has reset since, is not shown. Read-only: no tokens are spent.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

log = logging.getLogger("beaver.watch")

REFRESH_SECONDS = 60.0
MAX_AGE_SECONDS = 120.0  # the monitor's UsageFreshness.maximumAge for Codex
TIMEOUT_SECONDS = 15.0
WINDOWS = {300: "5h", 10080: "wk"}


def parse_limits(result: object) -> list[dict] | None:
    """[{'label', 'used', 'resets_at'}] from an account/rateLimits/read result, five-hour first; None if unusable."""
    if not isinstance(result, dict):
        return None
    buckets = result.get("rateLimitsByLimitId")
    if isinstance(buckets, dict):
        bucket = buckets.get("codex")
    else:
        legacy = result.get("rateLimits")
        bucket = legacy if isinstance(legacy, dict) and legacy.get("limitId") in (None, "codex") else None
    if not isinstance(bucket, dict):
        return None
    windows = []
    for key in ("primary", "secondary"):
        raw = bucket.get(key)
        if not isinstance(raw, dict) or not isinstance(raw.get("usedPercent"), (int, float)):
            continue
        label = WINDOWS.get(raw.get("windowDurationMins"))
        if label is None:
            continue
        resets = raw.get("resetsAt")
        windows.append({"label": label, "used": float(raw["usedPercent"]),
                        "resets_at": float(resets) if isinstance(resets, (int, float)) else None})
    windows.sort(key=lambda w: list(WINDOWS.values()).index(w["label"]))
    return windows or None


class CodexLimits:
    def __init__(self, executable: Path | None, clock: Callable[[], float] = time.time):
        self._exe = executable
        self._clock = clock
        self._reading: tuple[float, list[dict]] | None = None

    def view(self) -> list[dict] | None:
        """The last reading while it is fresh, minus any window that has reset since; None otherwise."""
        if self._reading is None:
            return None
        at, windows = self._reading
        now = self._clock()
        if now - at > MAX_AGE_SECONDS:
            return None
        shown = [w for w in windows if w["resets_at"] is None or w["resets_at"] > now]
        return shown or None

    async def run(self, on_change: Callable[[], Awaitable[None]]) -> None:
        """Refresh about every minute, sooner right after a known reset (like the monitor's nextRefresh)."""
        if self._exe is None or not self._exe.exists():
            return
        while True:
            windows = await self.read()
            if windows is not None:
                before = self._reading[1] if self._reading else None
                self._reading = (self._clock(), windows)
                if windows != before:
                    with suppress(Exception):
                        await on_change()
            resets = [w["resets_at"] for w in (windows or []) if w["resets_at"] and w["resets_at"] > self._clock()]
            wait = min(REFRESH_SECONDS, max(5.0, min(resets) - self._clock() + 1)) if resets else REFRESH_SECONDS
            await asyncio.sleep(wait)

    async def read(self) -> list[dict] | None:
        try:
            # Its own process group: the npm `codex` is a Node launcher whose child app-server shares our pipes, so
            # killing the launcher alone leaves the app-server running and proc.wait() waiting on the pipes forever.
            proc = await asyncio.create_subprocess_exec(
                str(self._exe), "app-server", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, cwd=str(Path.home()), start_new_session=True)
        except OSError as exc:
            log.warning("Codex limits: could not start Codex (%s)", type(exc).__name__)
            return None
        try:
            return await asyncio.wait_for(self._talk(proc), TIMEOUT_SECONDS)
        except (asyncio.TimeoutError, OSError, ValueError) as exc:
            log.warning("Codex limits: no answer (%s)", type(exc).__name__)
            return None
        finally:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()

    @staticmethod
    async def _talk(proc) -> list[dict] | None:
        def send(message: dict) -> None:
            proc.stdin.write((json.dumps(message) + "\n").encode())

        send({"id": 0, "method": "initialize", "params": {
            "clientInfo": {"name": "busy_beaver", "title": "Busy Beaver server", "version": "1.0"}}})
        await proc.stdin.drain()
        while True:
            line = await proc.stdout.readline()
            if not line:
                return None
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict) or message.get("id") not in (0, 1):
                continue  # notifications, including cached rate-limit ones from initialization
            if "error" in message:
                return None
            if message["id"] == 0:
                send({"method": "initialized"})
                send({"id": 1, "method": "account/rateLimits/read"})
                await proc.stdin.drain()
            else:
                return parse_limits(message.get("result"))
