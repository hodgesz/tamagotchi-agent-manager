"""Group Devin's reply paragraphs by a quiet gap within a turn."""

import asyncio
import logging
import time
from collections.abc import AsyncIterable, Awaitable, Callable
from dataclasses import replace

from config import DEFAULT_TURN_QUIET_SECONDS
from transport import Reply


timing_log = logging.getLogger("beaver.timing")


class TurnBuffer:
    def __init__(self, quiet_seconds: float = DEFAULT_TURN_QUIET_SECONDS, deadline_seconds: float = 360.0):
        self.quiet_seconds = quiet_seconds
        self.deadline_seconds = deadline_seconds
        self._started_at: float | None = None
        self._last_reply_at: float | None = None
        self._last_group_at: float | None = None
        self._replied_in_time = False
        self._seen: set[str] = set()
        self._replies: list[Reply] = []
        self._read_count = 0

    def begin(self, now: float) -> None:
        self.end()
        self._started_at = now

    def end(self) -> None:
        self._started_at = None
        self._last_reply_at = None
        self._last_group_at = None
        self._replied_in_time = False
        self._replies.clear()
        self._read_count = 0

    def add(self, reply: Reply) -> bool:
        """Accept a new reply in this turn using the same clock as begin and ready."""
        if reply.event_id in self._seen:
            return False
        self._seen.add(reply.event_id)
        if self._started_at is None or reply.received_at < self._started_at or not reply.text.strip():
            return False
        if self._last_reply_at is None or reply.received_at > self._last_reply_at:
            self._last_reply_at = reply.received_at
        self._replies.append(reply)
        return True

    def ready(self, now: float) -> bool:
        return (
            self._read_count < len(self._replies)
            and self._last_reply_at is not None
            and now - self._last_reply_at >= self.quiet_seconds
        )

    def take(self, *, whole_turn: bool = False) -> str:
        start = 0 if whole_turn else self._read_count
        unread = self._replies[self._read_count:]
        if unread:
            self._last_group_at = max(reply.received_at for reply in unread)
        paragraphs = sorted(self._replies[start:], key=lambda reply: reply.created_at)
        self._read_count = len(self._replies)
        return "\n".join(reply.text for reply in paragraphs)

    def take_group(self) -> tuple[str, str]:
        """Return turn context and the new replies in arrival order."""
        new_text = "\n".join(reply.text for reply in self._replies[self._read_count:])
        return self.take(whole_turn=True), new_text

    def mark_answered(self) -> None:
        if self._started_at is not None and self._last_group_at is not None:
            if self._last_group_at - self._started_at <= self.deadline_seconds:
                self._replied_in_time = True

    def expired(self, now: float) -> bool:
        return (
            self._started_at is not None
            and not self._replied_in_time
            and now - self._started_at >= self.deadline_seconds
        )


async def pump(
    replies: AsyncIterable[Reply],
    turns: TurnBuffer,
    on_group: Callable[[str, str], Awaitable[None]],
    clock: Callable[[], float] = time.monotonic,
    tick: float = 0.25,
    *,
    on_reply: Callable[[], Awaitable[None]] | None = None,
) -> None:
    async def receive() -> None:
        async for reply in replies:
            # The transport uses wall time for latency reporting.
            if turns.add(replace(reply, received_at=clock())) and on_reply is not None:
                await on_reply()

    reader = asyncio.create_task(receive())
    try:
        while True:
            now = clock()
            if turns.ready(now):
                group = turns.take_group()
                assert turns._last_group_at is not None
                timing_log.info("[timing] group-ready elapsed_ms=%.1f", (now - turns._last_group_at) * 1000)
                await on_group(*group)
            if reader.done():
                reader.result()
                if turns._read_count == len(turns._replies):
                    return
            await asyncio.sleep(tick)
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
