import itertools
"""Transport and summarizer for scripted DevinDash reply groups."""
import asyncio
import re
import time
from collections import deque
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

from llm import Item, Summary
from transport import ConfirmOrderError, Reply, audit


class FixtureTransport:
    def __init__(self, fixture: dict, log_path: str | Path, clock=time.monotonic, sleep=asyncio.sleep, loop: bool = False):
        # loop=True replays the script from the start after the last turn (demo servers).
        self._turns = itertools.cycle(fixture["turns"]) if loop else iter(fixture["turns"])
        self._log_path = log_path
        self._clock = clock
        self._sleep = sleep
        self._scheduled = asyncio.Event()
        self._pending = deque()
        self.sent: list[str] = []

    async def send(self, text: str, framing: str | None = None) -> None:
        if re.search(r"confirm\s*order", text, re.IGNORECASE):
            raise ConfirmOrderError("Refused to send CONFIRM ORDER text.")
        sent = text if framing is None else f"{framing}\n\n{text}"
        audit(self._log_path, "sent", text=sent)
        self.sent.append(sent)
        self._schedule_next_turn()

    async def send_confirm(self, total: Decimal) -> None:
        text = f"CONFIRM ORDER ${total:.2f}"
        audit(self._log_path, "confirm_sent", text=text, total=total)
        self.sent.append(text)
        self._schedule_next_turn(preserve_pending=True)

    def _schedule_next_turn(self, *, preserve_pending: bool = False) -> None:
        now = self._clock()
        if not preserve_pending:
            self._pending.clear()
        self._pending.extend(
            (now + group["after"], group["replies"]) for group in next(self._turns, [])
        )
        if preserve_pending:
            self._pending = deque(sorted(self._pending, key=lambda group: group[0]))
        if self._pending:
            self._scheduled.set()
        else:
            self._scheduled.clear()

    async def replies(self) -> AsyncIterator[Reply]:
        event_id = 0
        while True:
            await self._scheduled.wait()
            due, paragraphs = self._pending[0]
            now = self._clock()
            if now < due:
                await self._sleep(min(due - now, 0.25))
                continue
            self._pending.popleft()
            if not self._pending:
                self._scheduled.clear()
            for text in paragraphs:
                event_id += 1
                yield Reply(str(event_id), text, now, now)


class FixtureSummarizer:
    def __init__(self, fixture: dict):
        self._by_text = {}
        for turn in fixture["turns"]:
            paragraphs = []
            for group in turn:
                paragraphs.extend(group["replies"])
                self._by_text["\n".join(paragraphs)] = group["summary"]

    async def summarize(self, devin_text: str) -> Summary:
        fields = dict(self._by_text[devin_text])
        if fields["total"] is not None:
            fields["total"] = Decimal(fields["total"])
        fields["items"] = [Item(**item) for item in fields["items"]]
        return Summary(**fields)
