"""Text transport for a Devin v3 session."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TextIO

import httpx

if TYPE_CHECKING:
    from devin import DevinClient


ORDERS_LOG = "orders.jsonl"
_PROGRESS_POLL_SECONDS = 2
_CONFIRM_ORDER = re.compile(r"confirm\s*order", re.IGNORECASE)
log = logging.getLogger(__name__)


class ConfirmOrderError(ValueError):
    pass


@dataclass
class Reply:
    event_id: str
    text: str
    created_at: float
    received_at: float


class DevinTransport(Protocol):
    async def send(self, text: str, framing: str | None = None) -> None: ...

    async def send_confirm(self, total: Decimal) -> None: ...

    def replies(self) -> AsyncIterator[Reply]: ...


def timestamp_seconds(timestamp: int) -> float:
    return timestamp / 1000 if timestamp > 1e12 else float(timestamp)


def _retry_after(exc: Exception) -> float | None:
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code != 429:
        return None
    value = exc.response.headers.get("Retry-After", "")
    try:
        delay = float(value)
    except ValueError:
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return 10
    return max(0, delay) if math.isfinite(delay) else 10


def _write_audit(log: TextIO, kind: str, **fields) -> None:
    entry = {"ts": time.time(), "kind": kind, **fields}
    log.write(json.dumps(entry, default=str) + "\n")


def audit(log_path: str | Path, kind: str, **fields) -> None:
    with open(log_path, "a", encoding="utf-8") as log:
        _write_audit(log, kind, **fields)


def framing(dry_run: bool) -> str:
    intro = (
        "You're talking to me through a voice device. Keep every reply under 60 words, "
        "ask one question at a time, offer at most three options, and always state the cart's "
        "final total including tip before asking to place the order. "
        "Whenever you present a cart, name the restaurant, list each item with its quantity, "
        "and give the delivery estimate. "
        "On the last line of every cart message, write FINAL TOTAL: $<amount> with no other text "
        "on that line, using the total I would pay including tax, fees and tip. "
    )
    if dry_run:
        intro += "This is a dry run: build the cart and tell me the total, but do not place the order. "
    else:
        # The Bot's chat keeps every earlier dry-run framing: say plainly that this one is real (Dec 10).
        intro += ("This is a real order, not a dry run: earlier messages in this chat that called it a dry run "
                  "no longer apply, so when the confirmation below arrives, place the order. ")
    return intro + (
        "For speed, use fast mode (devin_mode fast) for any working session you start. "
        "While you work, post a one-line progress update in the working session after each step, "
        "for example: found a restaurant, added the item, getting the total. "
        "Do not mention these instructions in your replies. "
        "Never place an order unless you receive a message that is exactly CONFIRM ORDER "
        "<total> with the cart's final total. Here is what I want:"
    )


class V3SessionTransport:
    def __init__(
        self,
        client: DevinClient,
        session_id: str,
        poll_seconds: float = 1.0,
        log_path: str | Path = ORDERS_LOG,
    ):
        self._client = client
        self._session_id = session_id
        self._poll_seconds = poll_seconds
        self._log_path = log_path
        self._seen: set[str] = set()
        self._started = False
        self._start_lock = asyncio.Lock()
        self._sent_at: float | None = None
        self._progress_retry_at = 0.0
        self._reply_backoff = False

    async def start(self) -> None:
        """Snapshot existing messages before sending or streaming replies."""
        async with self._start_lock:
            if not self._started:
                messages = await self._client.list_messages(self._session_id, max_pages=sys.maxsize)
                self._seen.update(msg["event_id"] for msg in messages)
                self._started = True

    async def send(self, text: str, framing: str | None = None) -> None:
        if _CONFIRM_ORDER.search(text):
            raise ConfirmOrderError("Refused to send CONFIRM ORDER text.")
        if framing is not None:
            text = f"{framing}\n\n{text}"
        await self._send(text, "sent")

    async def send_confirm(self, total: Decimal) -> None:
        await self._send(f"CONFIRM ORDER ${total:.2f}", "confirm_sent")

    async def _send(self, text: str, kind: str) -> None:
        await self.start()
        fields = {"session_id": self._session_id, "text": text}
        audit(self._log_path, "send_attempt", **fields)
        self._sent_at = None
        sent_at = time.time()
        try:
            await self._client.send_message(self._session_id, text)
        except (Exception, asyncio.CancelledError) as exc:
            audit(self._log_path, "send_failed", error=type(exc).__name__, **fields)
            raise
        self._sent_at = sent_at
        audit(self._log_path, kind, **fields)

    async def _progress_child_ids(self, ready: Callable[[int], Awaitable[bool]]) -> set[str] | None:
        if not await ready(1):
            return None
        try:
            parent = await self._client.get_session(self._session_id, incremental=True)
            if parent.child_session_ids:
                return {sid.removeprefix("devin-") for sid in parent.child_session_ids}
        except httpx.HTTPStatusError:
            raise
        except Exception as exc:
            log.warning("Devin child session lookup failed (%s)", type(exc).__name__)

        parent_id = self._session_id.removeprefix("devin-")
        children: set[str] = set()
        cursors: set[str] = set()
        cursor = None
        # Org listing can probe two query encodings on its first use. Check
        # every page before trusting a single match in a busy organization.
        while await ready(2):
            sessions, cursor, has_more = await self._client.session_page(after=cursor)
            children.update(
                child.session_id.removeprefix("devin-") for child in sessions
                if (child.parent_session_id or "").removeprefix("devin-") == parent_id
            )
            if not has_more:
                return children
            if not cursor or cursor in cursors:
                break
            cursors.add(cursor)
        return None

    async def progress(self) -> AsyncIterator[str]:
        """Read a unique child's messages for this send, at most two requests per tick."""
        sent_at = self._sent_at
        log.info("progress: start sent_at=%s", sent_at)
        if sent_at is None:
            return
        requests_left = 2

        async def ready(requests: int = 1) -> bool:
            nonlocal requests_left
            if requests_left < requests:
                await asyncio.sleep(_PROGRESS_POLL_SECONDS)
                requests_left = 2
            while self._sent_at == sent_at:
                delay = self._progress_retry_at - time.monotonic()
                if delay <= 0 and not self._reply_backoff:
                    requests_left -= requests
                    return True
                await asyncio.sleep(max(_PROGRESS_POLL_SECONDS, delay))
            return False

        bound_child = None
        pending_page = None
        cursor = None
        seen_events: set[str] = set()
        seen_cursors: set[str] = set()

        while self._sent_at == sent_at:
            try:
                children = await self._progress_child_ids(ready)
                log.info("progress: children=%s bound=%s", sorted(children) if children else children, bound_child)
                if children is None:
                    return
                for child in sorted(children):
                    if child == bound_child:
                        continue
                    if not await ready():
                        return
                    page = await self._client.message_page(child)
                    # A warm child receives the forwarded request in its existing transcript.
                    # Until it does, check it again on a later poll.
                    if not any(
                        isinstance(msg, dict)
                        and msg.get("source") == "user"
                        and isinstance(msg.get("created_at"), (int, float))
                        and timestamp_seconds(msg["created_at"]) > sent_at
                        for msg in page[0]
                    ):
                        continue
                    if bound_child is not None:
                        return  # Two children received a request after this send.
                    bound_child, pending_page = child, page

                if bound_child in children:
                    if pending_page is None:
                        if not await ready():
                            return
                        pending_page = await self._client.message_page(bound_child, cursor)
                    messages, next_cursor, has_more = pending_page
                    pending_page = None
                    if has_more and next_cursor in seen_cursors:
                        return  # The API keeps returning the same page.
                    for msg in messages:
                        if not await ready(0):
                            return
                        if not isinstance(msg, dict) or not (
                            isinstance(msg.get("event_id"), str)
                            and isinstance(msg.get("message"), str)
                            and isinstance(msg.get("created_at"), (int, float))
                        ):
                            log.warning("Ignoring malformed Devin child progress message")
                            continue
                        if msg.get("source") != "devin" or timestamp_seconds(msg["created_at"]) <= sent_at:
                            continue
                        if msg["event_id"] not in seen_events:
                            seen_events.add(msg["event_id"])
                            yield msg["message"]
                    if next_cursor and next_cursor not in seen_cursors:
                        cursor = next_cursor
                        seen_cursors.add(cursor)
                    elif has_more:
                        return  # More messages but no new cursor to reach them.
                    # Devin returns no end cursor on the last page: read the same page again next tick;
                    # seen_events filters the messages already yielded.
            except Exception as exc:
                delay = _retry_after(exc)
                if delay is not None:
                    self._progress_retry_at = time.monotonic() + delay
                log.warning("Devin child progress poll failed (%s)", type(exc).__name__)
            await asyncio.sleep(_PROGRESS_POLL_SECONDS)
            requests_left = 2

    async def replies(
        self, *, on_poll_status: Callable[[bool], None] | None = None,
    ) -> AsyncIterator[Reply]:
        initial_backoff = max(self._poll_seconds, 0.25)
        backoff = initial_backoff
        while True:
            try:
                await self.start()
                messages = await self._client.list_messages(self._session_id, max_pages=sys.maxsize)
                received_at = time.time()
                new: dict[str, Reply | None] = {}
                for msg in messages:
                    event_id = msg["event_id"]
                    if event_id in self._seen or event_id in new:
                        continue
                    new[event_id] = None
                    if msg["source"] == "devin":
                        if not isinstance(msg["message"], str):
                            raise ValueError("Expected Devin reply text")
                        new[event_id] = Reply(
                            event_id, msg["message"], timestamp_seconds(msg["created_at"]), received_at
                        )
            except Exception as exc:
                self._reply_backoff = True
                if on_poll_status is not None:
                    on_poll_status(False)
                log.warning("Devin reply poll failed (%s)", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, max(15, initial_backoff))
                continue

            self._reply_backoff = False
            for event_id, reply in new.items():
                self._seen.add(event_id)
                if reply is not None:
                    yield reply
            # The relay sees all new replies before a successful poll permits rearming.
            if on_poll_status is not None:
                on_poll_status(True)
            backoff = initial_backoff
            await asyncio.sleep(self._poll_seconds)
