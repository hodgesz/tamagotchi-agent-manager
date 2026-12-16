"""Relay DevinDash turns and gate order confirmation on the user's hold."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import TYPE_CHECKING

import llm
import transport as transport_module
from turns import pump

if TYPE_CHECKING:
    from llm import Summary


log = logging.getLogger(__name__)
timing_log = logging.getLogger("beaver.timing")
_CONFIRM_ORDER = re.compile(r"confirm\s*order", re.IGNORECASE)
# Devin's answer to a discard when there was no cart ("DoorDash shows no active carts, so there was nothing to
# discard", Dec 9): the summarizer calls it status, not discarded, and the relay stayed busy for good.
_NOTHING_TO_DISCARD = re.compile(
    r"\bnothing to discard\b|\bno cart to discard\b|\bcart (?:is|was) already empty\b"
    r"|\b(?:shows|has|there (?:are|were|is|was)) no (?:active |open )?(?:\w+ )?carts?\b"
    r"|\bno (?:active |open )?(?:\w+ )?carts? (?:remain|are left|left)\b",
    re.IGNORECASE,
)
_APPROVAL_PHRASE = (
    r"(?:yes|yeah|yep|sure|ok(?:ay)?|place it|order it|go ahead|do it|"
    r"confirm|buy it|sounds good|thats fine)"
)
_SPOKEN_APPROVAL = re.compile(rf"{_APPROVAL_PHRASE}(?: (?:and )?{_APPROVAL_PHRASE})*")
_EXPLICIT_CHECKOUT = re.compile(
    r"\b(?:place (?:it|that|(?:the|my) order)|order (?:it|that)|check ?out|"
    r"(?:confirm|submit|complete|finalize) (?:(?:the|my) )?order|"
    r"buy (?:it|that)|pay (?:for (?:it|that)|now))\b"
)
_NEGATIONS = {"not", "dont", "never", "no", "without"}
_DISCARD = "Please discard the cart and remove everything from it. Do not place any order."
_REPEAT_TOTAL = "Tap to hear the total again"
_SUMMARY_SECONDS = 20
_RESULT_SECONDS = 10
_PROGRESS_STOP_MOODS = {"confirm", "ordered", "error"}
_GROUP_MOOD = {"status": "thinking", "question": "idle", "error": "error"}
_SENTENCE_BREAK = re.compile(r"""[.!?]+["'’”)]*(?:\s+|(?=[A-Z]))|\n+""")
_PROGRESS_STAGE = re.compile(
    r"\b(?:(?P<searching>searching|looking (?:for|through)|browsing|checking (?:nearby )?restaurants"
    r"|check(?:ing)? (?:[\w-]+ ){0,3}availability)"
    r"|(?P<found>found|located)|(?P<adding>adding|added)"
    r"|(?P<pricing>pricing|(?:getting|checking|calculating|fetching) (?:the |your )?"
    r"(?:final )?(?:total|prices?|costs?|fees)))\b", re.I,
)
_PROGRESS_CAPTIONS = {
    "searching": "Looking for restaurants…", "found": "Found a restaurant.",
    "adding": "Adding your items…", "pricing": "Getting the total…",
}
_STORE_PREFIX = re.compile(r"\b(?:at|from) +", re.I)
_STORE_END = re.compile(
    r"[,;:!?…]| (?:which|with|for|on|and (?:we|I|it|they))\b"
    r"|(?<!\bSt)(?<!\bDr)(?<!\bMr)(?<!\bMt)(?<![A-Z]\.[A-Z])\.(?=\s|$)"
)
_STORE_NAME = re.compile(r"(?:[^\W_]|['&. -]){2,40}")
_NAME_JOINERS = {"&", "-", "and", "of", "in", "the", "de", "la"}
_ORDER_REPLY = re.compile(
    r"\$|\b(?:total|usd|dollar|pric(?:e|ing)|cost|order|cart|basket|checkout|submit|"
    r"plac(?:e|ing)|confirm|discard|remov(?:e|ing|al)|empt(?:y|ied|ies)|deliver|pay|"
    r"charg(?:e|ing)|went\s+through\b)",
    re.IGNORECASE,
)


def _command(text: str) -> str:
    return " ".join(text.casefold().split()).rstrip(".!?")


# Example progress line: "Demo Burrito Bar has a Grilled Squash Burrito available."
_HAS_AVAILABLE = re.compile(r"^(?P<name>[A-Z][\w'&.-]*(?: [A-Z0-9&][\w'&.-]*){0,5}) (?:has|offers) .*\bavailable\b")


def _progress_caption(text: str) -> str:
    has = _HAS_AVAILABLE.match(text)
    if has and _STORE_NAME.fullmatch(has["name"]):
        return f"Found {has['name'].rstrip('.')}."
    match = _PROGRESS_STAGE.search(text)
    if not match:
        return ""
    if match.lastgroup == "found":
        prefix = _STORE_PREFIX.search(text, match.end())
        if prefix and not _SENTENCE_BREAK.search(text, match.end(), prefix.start()):
            name = _STORE_END.split(text[prefix.end():], maxsplit=1)[0].strip()
            if _STORE_NAME.fullmatch(name) and name[0].isupper() and all(
                word[0].isupper() or word[0].isdigit() or word in _NAME_JOINERS for word in name.split()
            ):
                return f"Found {name.rstrip('.')}."
    return _PROGRESS_CAPTIONS[match.lastgroup]


_CANCEL = re.compile(
    r"(?:please )?(?:(?:(?:could|can) you )?cancel|never ?mind)"
    r"(?: (?:it|that|this|the order|my order|this order|the cart|my cart|everything|please))*"
    r"|(?:please )?stop (?:the order|my order|the cart|my cart|everything)(?: please)?"
)


def is_cancel(text: str) -> bool:
    """Recognize complete discard requests, including an explicit order or cart for 'stop'."""
    return _CANCEL.fullmatch(_spoken_words(text)) is not None


def is_stop(text: str) -> bool:
    return _spoken_words(text) in {"stop", "stop it", "stop that"}


def _spoken_words(text: str) -> str:
    words = re.findall(r"[^\W_]+", text.casefold().replace("’", "").replace("'", ""))
    return " ".join(words)


def spoken_approval(text: str) -> bool:
    """Match only complete approval phrases, so 'yes, add fries' remains a change."""
    return _SPOKEN_APPROVAL.fullmatch(_spoken_words(text)) is not None


def explicit_checkout_phrase(text: str) -> bool:
    """True for "place the order" style phrases, but not when negated ("don't place the order")."""
    words = _spoken_words(text)
    for match in _EXPLICIT_CHECKOUT.finditer(words):
        if not _NEGATIONS.intersection(words[:match.start()].split()[-2:]):
            return True
    return False


def checkout_intent(text: str) -> bool:
    return spoken_approval(text) or explicit_checkout_phrase(text)


class OrderRelay:
    def __init__(self, cfg, transport, summarizer, turns, emit, clock=time.monotonic):
        self.cfg = cfg
        self.transport = transport
        self.summarizer = summarizer
        self.turns = turns
        self.emit = emit
        self.clock = clock
        self._lock = asyncio.Lock()
        self.progress_listener: Callable[[str], Awaitable[None]] | None = None
        self.progress_end_listener: Callable[[], Awaitable[None]] | None = None
        self.progress_caption = ""
        self._progress_task: asyncio.Task | None = None
        self._job_started_at: float | None = None
        self._reply_deadline: float | None = None

        self._mood = "idle"
        self._caption = ""
        self._items: list[llm.Item] = []
        self._total: Decimal | None = None
        self._store: str | None = None
        self._eta: str | None = None
        self._last_spoken = ""
        self._speech_id = 0
        self.speech_generation = 0

        self._order_open = False
        self._cart_pending = False
        self._discard_pending = False
        self._discard_sent = False
        self._silent_discard = False
        self._next_order: str | None = None
        self._live_in_flight = False
        self._result_until: float | None = None
        self._dry_run_result = False
        self._approval_id: int | None = None
        self._approval_until: float | None = None
        self._poll_healthy = True
        self._heard_before_outage = False
        self._turn_id = 0
        self._reply_version = 0
        self._cart_reply_version: int | None = None
        self._split_cart_total: Decimal | None = None

    @property
    def cart_pending(self) -> bool:
        return self._cart_pending and not self._live_in_flight and self._result_until is None

    @property
    def busy(self) -> bool:
        return (self._mood == "thinking" and self._order_open) or self._live_in_flight or self._discard_pending

    @property
    def busy_elapsed_seconds(self) -> int:
        return int(self.clock() - self._job_started_at) if self._job_started_at is not None else 0

    @property
    def presentation_id(self) -> int | None:
        return self._approval_id

    @property
    def displayed_total(self) -> str | None:
        return f"${self._total:.2f}" if self._total is not None else None

    def state_payload(self) -> dict:
        items = [f"{item.quantity}× {' '.join(item.name.split())}" for item in self._items[:4]]
        if len(self._items) > 4:
            items[3] = f"+{len(self._items) - 3} more"
        return {
            "type": "state",
            "mood": self._mood,
            "caption": self._caption,
            "items_count": max(0, min(99, sum(item.quantity for item in self._items))),
            "total": self.displayed_total,
            "eta": self._eta,
            "store": self._store,
            "items": items,
            "dry_run": self._dry_run_result,
        }

    async def handle_text(self, text: str) -> None:
        command = _command(text)
        if not command or is_stop(text):
            return
        async with self._lock:
            if is_cancel(text):
                await self._cancel()
            elif command == "repeat":
                await self._repeat()
            elif _CONFIRM_ORDER.search(text):
                return
            elif not self.cart_pending and explicit_checkout_phrase(text):
                await self._speak(self._mood, "Only the hold button can place an order.")
            elif self._discard_pending:
                if self._silent_discard and self._next_order is None:
                    self._next_order = text
            elif self._result_until is not None:
                if self._dry_run_result:
                    self._next_order = text
                    await self._start_discard(silent=True)
            elif self._mood == "thinking" or self._live_in_flight:
                await self._speak("thinking", "Devin's still working on it.")
            elif self._cart_pending:
                if checkout_intent(text):
                    # Spoken approval never reaches DevinDash. In confirm mood the cart stays armed and
                    # the Conversation speaks the hold reminder; otherwise the total must be heard first.
                    if self._mood == "idle" and self._caption == _REPEAT_TOTAL:
                        await self._speak("idle", f"{_REPEAT_TOTAL}, or say cancel.", caption=_REPEAT_TOTAL)
                    elif self._mood != "confirm" and self._last_spoken:
                        await self._speak(self._mood, self._last_spoken)
                else:
                    self._clear_approval()
                    self._clear_cart()
                    self._last_spoken = ""
                    await self._send_user_text(text, caption="Updating your order…")
            else:
                await self._send_user_text(text)

    async def handle_client(self, msg: dict) -> None:
        kind = msg["type"]
        if kind == "speak_done":
            # The speech sink may acknowledge playback during emit().
            speak_id = msg.get("id")
            if (
                type(speak_id) is int
                and speak_id == self._approval_id
                and self._approval_until is None
            ):
                self._approval_until = self.clock() + 60
            return

        if kind == "confirm_hold":
            hold_id = msg.get("id")
            if type(hold_id) is not int or hold_id != self._approval_id:
                return
            async with self._lock:
                if hold_id == self._approval_id and msg.get("total") == self.displayed_total:
                    await self._confirm()
            return

        async with self._lock:
            if kind == "tap":
                await self._repeat()
            elif kind == "cancel":
                await self._cancel()

    async def run_replies(self) -> None:
        if isinstance(self.transport, transport_module.V3SessionTransport):
            replies = self.transport.replies(on_poll_status=self._on_poll_status)
        else:
            replies = self.transport.replies()
        try:
            await pump(replies, self.turns, self.handle_group, clock=self.clock, on_reply=self.on_reply)
        finally:
            task = self._progress_task
            await self._stop_progress()
            if task:
                await asyncio.gather(task, return_exceptions=True)

    async def _stop_progress(self) -> None:
        self.progress_caption = ""
        if self._progress_task is not None:
            self._progress_task.cancel()
            self._progress_task = None
        if self.progress_end_listener is not None:
            try:
                await self.progress_end_listener()
            except Exception as exc:
                log.warning("Devin progress cancellation failed (%s)", type(exc).__name__)

    async def _watch_progress(self, turn_id: int) -> None:
        seen: set[str] = set()
        log.info("progress: watching turn %s", turn_id)
        try:
            async for message in self.transport.progress():
                for line in message.splitlines():
                    caption = _progress_caption(line.strip())
                    if caption:
                        log.info("progress: %s", caption)  # Fixed stage captions only, never Devin's raw text.
                    if not caption or caption in seen:
                        continue
                    async with self._lock:
                        if turn_id != self._turn_id or self._mood in _PROGRESS_STOP_MOODS or not self._order_open:
                            log.info("progress: stop (turn %s/%s, mood %s, open %s)",
                                     turn_id, self._turn_id, self._mood, self._order_open)
                            return
                        if self._mood != "thinking":
                            continue  # Devin asked a question: keep it on screen, keep watching the job.
                        seen.add(caption)
                        self.progress_caption = caption
                        await self._set_state("thinking", caption)
                    if self.progress_listener is not None:
                        try:
                            await self.progress_listener(caption)
                        except Exception as exc:
                            log.warning("Devin progress listener failed (%s)", type(exc).__name__)
        except Exception as exc:
            log.warning("Devin progress stream failed (%s)", type(exc).__name__)

    def _on_poll_status(self, healthy: bool) -> None:
        # A failed poll revokes approval: Devin may change the cart while we cannot read it. A cart the user
        # already heard is not re-announced on recovery; the screen asks for a tap to hear it again.
        self._poll_healthy = healthy
        if not healthy:
            if self._approval_until is not None:
                self._heard_before_outage = True
            self._clear_approval()

    async def on_reply(self) -> None:
        # This runs without waiting for a handler that is summarizing or emitting speech.
        self._reply_version += 1
        self._clear_approval()

    async def handle_group(self, devin_text: str, new_text: str | None = None) -> None:
        """Summarize the turn and verify any cart total it states."""
        if not devin_text.strip():
            return
        await self.on_reply()
        turn_id = self._turn_id
        reply_version = self._reply_version
        latest_text = devin_text if new_text is None else new_text
        started = time.monotonic()
        summary = self._verbatim_summary(devin_text, latest_text)
        mode = "verbatim" if summary is not None else "provider"
        try:
            if summary is None:
                async with asyncio.timeout(_SUMMARY_SECONDS):
                    summary = await self.summarizer.summarize(devin_text)
        except Exception as exc:
            log.warning("Devin summary failed (%s)", type(exc).__name__)
            summary = llm.SummaryFailure("I didn't catch Devin's reply.", "status", None, None, [], None)
        finally:
            timing_log.info("[timing] summary elapsed_ms=%.1f mode=%s", (time.monotonic() - started) * 1000, mode)
        if summary.kind == "question" and "?" not in latest_text:
            # The summary model sometimes calls "I'll check the price..." a question; Devin's questions end in "?".
            summary.kind = "status"

        async with self._lock:
            if turn_id != self._turn_id:
                return
            # A placement in this checkout still counts if a newer reply was buffered.
            if self._live_in_flight and summary.kind == "placed":
                await self._show_placed(summary)
                return
            # Replies can arrive while this group is summarizing. Keep the price evidence
            # for the next group, while letting only the latest group present a cart.
            verified_total = self._cart_total(devin_text, latest_text, summary)
            if reply_version != self._reply_version:
                return
            if self._discard_pending and not self._live_in_flight:
                if summary.kind == "discarded" or _NOTHING_TO_DISCARD.search(latest_text):
                    await self._finish_discard()
                return
            if self._result_until is not None:
                if not self._dry_run_result:
                    if summary.eta and summary.eta != self._eta:
                        self._eta = summary.eta
                        await self.emit(self.state_payload())
                    return
                if summary.kind != "cart":
                    return
            if summary.kind == "cart":
                await self._show_cart(verified_total, summary, reply_version)
                return
            if summary.kind == "placed":
                await self._show_placed(summary)
                return
            if summary.kind == "discarded":
                return

            if summary.kind != "status":
                self.turns.mark_answered()
            mood = _GROUP_MOOD[summary.kind]
            spoken = summary.spoken
            if self._live_in_flight:
                if summary.kind == "error":
                    spoken = "Devin reported a problem. Check the order in the Devin app."
            elif summary.kind == "error":
                self._end_order()
            else:
                self._total = None
                if isinstance(summary, llm.SummaryFailure):
                    mood = "idle"
            await self._speak(mood, spoken)

    def _verbatim_summary(self, turn_text: str, latest_text: str) -> Summary | None:
        if (
            not self.cfg.verbatim_short_replies
            or self._cart_pending
            or self._live_in_flight
            or self._discard_pending
            or self._result_until is not None
        ):
            return None
        stripped = latest_text.strip()
        # An earlier group can contain cart details even if its summary failed.
        if (
            not stripped
            or len(latest_text) > 200
            or len(_SENTENCE_BREAK.split(stripped)) > 2
            or _ORDER_REPLY.search(turn_text)
            or any(char.isdigit() for char in turn_text)
        ):
            return None
        kind = "question" if stripped.endswith("?") else "status"
        return llm.Summary(latest_text, kind, None, None, [], None)

    async def handle_timer(self) -> None:
        async with self._lock:
            now = self.clock()
            if self._result_until is not None and now >= self._result_until:
                if self._dry_run_result:
                    await self._start_discard(silent=True)
                else:
                    self._end_order()
                    await self._set_state("idle")
            elif self._approval_until is not None and now >= self._approval_until:
                self._clear_approval()
                await self._set_state("idle", _REPEAT_TOTAL)
            elif self._discard_pending and self._discard_sent and not self._live_in_flight:
                if self.turns.expired(now):
                    await self._discard_failed("Cart discard is unconfirmed. Say cancel to retry.")
            elif self._mood == "thinking" and self._reply_deadline is not None and now >= self._reply_deadline:
                # Devin may still be completing a live checkout after a reply timeout.
                if not self._live_in_flight:
                    self._end_order()
                await self._speak("error", "I lost Devin for a moment.")
            elif self._mood == "confirm" and self._approval_id is None and self._total is not None:
                if self._heard_before_outage:
                    self._heard_before_outage = False
                    await self._set_state("idle", _REPEAT_TOTAL)
                else:
                    await self._present_cart(self._total)

    def _begin_turn(self) -> None:
        self._turn_id += 1
        self._reply_version += 1
        self._split_cart_total = None
        self._job_started_at = self.clock()
        self._reply_deadline = self._job_started_at + self.turns.deadline_seconds
        self.turns.begin(self._job_started_at)

    async def _send_user_text(self, text: str, *, caption: str | None = None) -> None:
        prompt = None if self._order_open else transport_module.framing(self.cfg.dry_run)
        if not self._order_open:
            self.speech_generation += 1
        self._order_open = True
        await self._stop_progress()
        self._begin_turn()
        self._mood = "thinking"
        self._caption = text if caption is None else caption
        try:
            await self.transport.send(text, framing=prompt)
        except Exception as exc:
            log.warning("Devin message send failed (%s)", type(exc).__name__)
            await self._speak("thinking", "Devin's reply is unconfirmed. Say cancel to discard the cart.")
        else:
            await self.emit(self.state_payload())
            if hasattr(self.transport, "progress"):
                self._progress_task = asyncio.create_task(self._watch_progress(self._turn_id))

    async def _set_state(self, mood: str, caption: str = "") -> None:
        if mood == "thinking" and self._mood != mood and self._order_open:
            # A status can reopen the wait after a Bot question answered the turn.
            # Preserve the buffered Bot messages used to verify subsequent carts.
            self._reply_deadline = self.clock() + self.turns.deadline_seconds
        self._mood = mood
        self._caption = caption
        # Progress belongs to the open job, not to the momentary mood: a Devin acknowledgement summarised as
        # idle must not stop it. It stops when a cart or result is shown, on errors, or when the order ends.
        if mood in _PROGRESS_STOP_MOODS or not self._order_open:
            await self._stop_progress()
        await self.emit(self.state_payload())

    async def _speak(self, mood: str, text: str, *, caption: str | None = None, present_cart: bool = False) -> None:
        self._last_spoken = text
        self._speech_id += 1
        await self._set_state(mood, text if caption is None else caption)
        if present_cart and self._poll_healthy and self._cart_reply_version == self._reply_version:
            self._approval_id = self._speech_id
        await self.emit({"type": "speak", "id": self._speech_id, "text": text, "audio_url": None})

    def _cart_total(self, turn_text: str, latest_text: str, summary: Summary) -> Decimal | None:
        split_total, self._split_cart_total = self._split_cart_total, None
        if isinstance(summary, llm.SummaryFailure) or summary.kind not in {"cart", "status"}:
            return None
        stated_total = llm.stated_final_total(turn_text)
        if stated_total is None:
            return None
        if stated_total != llm.stated_final_total(latest_text) and (
            stated_total != split_total or llm.contains_dollar_amount(latest_text)
        ):
            return None

        # Only an incomplete cart can carry its price into another group.
        if not summary.items:
            self._split_cart_total = stated_total
        return llm.verified_total(turn_text, summary)

    async def _show_cart(self, verified_total: Decimal | None, summary: Summary, reply_version: int) -> None:
        has_items = summary.items and all(item.quantity > 0 and item.name.strip() for item in summary.items)
        total = verified_total if has_items else None
        transport_module.audit(
            self.cfg.orders_log,
            "cart",
            items=[{"name": item.name, "quantity": item.quantity} for item in summary.items],
            total=summary.total,
            total_text=summary.total_text,
            verified_total=verified_total,
            store=summary.store,
            eta=summary.eta,
        )
        if self._live_in_flight:
            return
        if self._result_until is not None and (total is None or total == self._total):
            return

        if self._result_until is not None:
            self.speech_generation += 1
        self._result_until = None
        self._dry_run_result = False
        self._order_open = True
        self._cart_pending = True
        self._total = total
        self._cart_reply_version = reply_version
        self._items = summary.items
        self._store = summary.store
        self._eta = summary.eta
        if total is None:
            await self._speak("idle", summary.spoken)
            return

        self.turns.mark_answered()
        if total > self.cfg.max_order_total:
            await self._speak(
                "idle",
                f"That's ${total:.2f}, above your ${self.cfg.max_order_total:f} limit. "
                "Confirm it in the Devin app.",
            )
        elif self._poll_healthy:
            await self._present_cart(total)
        else:
            await self._set_state("confirm", "Waiting for Devin to reconnect")

    async def _present_cart(self, total: Decimal) -> None:
        if not self._poll_healthy or self._cart_reply_version != self._reply_version:
            return
        self._clear_approval()
        labels = [f"{'one' if item.quantity == 1 else item.quantity} {item.name}" for item in self._items]
        items = labels[-1]
        if len(labels) > 1:
            items = f"{', '.join(labels[:-1])} and {items}"
        items = items[:1].upper() + items[1:]
        store = f" from {self._store}" if self._store else ""
        eta = f", arriving in {self._eta}" if self._eta else ""
        await self._speak(
            "confirm",
            f"{items}{store}, ${total:.2f} total{eta}. Hold the button to order.",
            present_cart=True,
        )

    async def _repeat(self) -> None:
        if self._discard_pending or self._live_in_flight:
            return
        if self._result_until is not None:
            await self._speak("ordered", self._last_spoken, caption=self._caption)
        elif self._total is not None and self._total <= self.cfg.max_order_total:
            await self._present_cart(self._total)
        elif self._last_spoken:
            await self._speak(self._mood, self._last_spoken)

    async def _confirm(self) -> None:
        total = self._total
        if (
            not self._poll_healthy
            or self._approval_until is None
            or self.clock() >= self._approval_until
            or self._cart_reply_version != self._reply_version
            or total is None
            or total > self.cfg.max_order_total
            or self._result_until is not None
            or self._live_in_flight
        ):
            return

        self._clear_approval()
        transport_module.audit(self.cfg.orders_log, "confirm", dry_run=self.cfg.dry_run, total=total)
        if self.cfg.dry_run:
            self._dry_run_result = True
            self._result_until = self.clock() + _RESULT_SECONDS
            store = f" from {self._store}" if self._store else ""
            await self._speak(
                "ordered", f"Dry run: I'd have ordered{store} for ${total:.2f}. Nothing was sent.",
                caption="Dry run, nothing ordered",
            )
            return

        self._live_in_flight = True
        self._mood = "thinking"
        self._caption = "Placing your order…"
        self._begin_turn()
        try:
            await self.transport.send_confirm(total)
        except Exception as exc:
            log.warning("Devin confirm send failed (%s)", type(exc).__name__)
            await self._speak("error", "Devin's checkout is unconfirmed. Check the order in the Devin app.")
            return
        await self.emit(self.state_payload())

    async def _show_placed(self, summary: Summary) -> None:
        self._live_in_flight = False
        self._discard_pending = self._discard_sent = False
        self.turns.mark_answered()
        self._dry_run_result = False
        self._result_until = self.clock() + _RESULT_SECONDS
        self._store = summary.store or self._store
        self._eta = summary.eta
        store = f" from {self._store}" if self._store else ""
        eta = f" Arriving in {self._eta}." if self._eta else ""
        await self._speak("ordered", f"Ordered{store}.{eta}", caption="Ordered")

    async def _cancel(self) -> None:
        self._next_order = None
        if self._result_until is not None and not self._dry_run_result:
            self._end_order()
            await self._set_state("idle")
        else:
            await self._start_discard(silent=self._dry_run_result)

    async def _start_discard(self, *, silent: bool) -> None:
        if self._discard_sent:
            return
        self._clear_approval()
        self.speech_generation += 1
        self._result_until = None
        self._dry_run_result = False
        self._discard_pending = self._discard_sent = True
        self._silent_discard = silent or self._silent_discard
        if not self._live_in_flight:
            self._clear_cart()
        self._last_spoken = ""
        if self._silent_discard:
            await self._set_state("idle")
        else:
            await self._stop_progress()
        if not self._live_in_flight:
            self._begin_turn()
        try:
            await self.transport.send(_DISCARD, framing=None)
        except Exception as exc:
            log.warning("Devin discard send failed (%s)", type(exc).__name__)
            await self._discard_failed("Couldn't discard the cart. Say cancel to retry.")
            return
        if not self._silent_discard:
            await self._set_state("thinking", "Discarding the cart…")

    async def _discard_failed(self, caption: str) -> None:
        self._discard_sent = False
        await self._set_state("idle" if self._silent_discard else "error", caption)

    async def _finish_discard(self) -> None:
        next_order = self._next_order
        self._end_order()
        if next_order is not None:
            await self._send_user_text(next_order)
        elif self._mood != "idle" or self._caption:
            await self._set_state("idle")

    def _clear_approval(self) -> None:
        self._approval_id = None
        self._approval_until = None

    def _clear_cart(self) -> None:
        self._cart_pending = False
        self._total = None
        self._cart_reply_version = None
        self._split_cart_total = None
        self._items = []
        self._store = None
        self._eta = None

    def _end_order(self) -> None:
        self._job_started_at = None
        self._reply_deadline = None
        self._turn_id += 1
        self._reply_version += 1
        self.speech_generation += 1
        self.turns.end()
        self._clear_approval()
        self._clear_cart()
        self._order_open = False
        self._discard_pending = self._discard_sent = self._silent_discard = False
        self._next_order = None
        self._live_in_flight = False
        self._result_until = None
        self._dry_run_result = False
        self._last_spoken = ""
