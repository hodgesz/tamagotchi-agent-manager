"""Coordinate the front agent, relay updates, and push-to-talk playback."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from itertools import count
from typing import Protocol

from agent import FALLBACK_REPLY, AskDevin, FrontAgent, money_safe, redact_relay_prose
from order import OrderRelay, checkout_intent, explicit_checkout_phrase, is_cancel, is_stop
from tts_stream import clauses

log = logging.getLogger(__name__)

_PROGRESS_INTERVAL = 15
_STATUS_QUESTIONS = {
    "any update", "any updates", "any news", "any progress", "what's the status",
    "what's the latest", "how's it going", "how's my order coming along",
    "what's happening", "is it ready", "how long", "status",
}


class SpeechOut(Protocol):
    async def say(
        self, text: str, *, source: str, alert: bool = False, speak_id: int | None = None,
    ) -> int: ...

    async def cancel_all(self) -> None: ...


class Conversation:
    def __init__(
        self, agent: FrontAgent, relay: OrderRelay, speech: SpeechOut, *, clock=time.monotonic,
    ):
        self.agent = agent
        self.relay = relay
        self.speech = speech
        self._clock = clock
        self._holding = False
        self._generation = 0
        self._agent_tasks: set[asyncio.Task] = set()
        self._agent_ids = count(1_000_000)
        self._playing_agent: set[int] = set()
        self._progress_ids: set[int] = set()
        self._waiting_status_answers = 0
        self._playing_relay: set[int] = set()
        self._pending_relay: tuple[int, str, bool] | None = None
        self._last_relay = ""
        self._last_progress_spoken = float("-inf")
        self.relay.progress_listener = self.on_relay_progress
        self.relay.progress_end_listener = self._end_progress

    def _status(self) -> str:
        state = self.relay.state_payload()
        items = ", ".join(state.get("items") or [])
        line = (
            f"mood={state['mood']} | store={state.get('store') or ''} | items={items} | "
            f"ETA={state.get('eta') or ''}"
        )
        if progress := self.relay.progress_caption:
            line += f" | progress={progress}"
        return " ".join(f"{line} | last={self._last_relay}".split())

    async def _say_agent(self, text: str, *, progress: bool = False) -> None:
        speak_id = next(self._agent_ids)
        # A sink can report completion from inside say().
        self._playing_agent.add(speak_id)
        if progress:
            self._progress_ids.add(speak_id)
        try:
            if not progress:
                await self._cancel_progress_speech()
            await self.speech.say(text, source="agent", speak_id=speak_id)
        except BaseException:
            await self.on_speech_finished(speak_id)
            raise

    async def _cancel_progress_speech(self) -> None:
        # A sink may report completion before every device has played the audio.
        if self._progress_ids:
            self._playing_agent.difference_update(self._progress_ids)
            self._progress_ids.clear()
            await self.speech.cancel_all()

    async def _end_progress(self) -> None:
        self._waiting_status_answers = 0
        await self._cancel_progress_speech()

    async def _release_status_answers(self) -> None:
        # The output can only cancel all playback. Queue progress behind other
        # speech so revoking it later cannot interrupt an unrelated utterance.
        if self._holding or self._playing_relay or self._pending_relay:
            return
        if self._playing_agent - self._progress_ids:
            return
        while self._waiting_status_answers:
            self._waiting_status_answers -= 1
            await self._say_agent(self._status_answer(), progress=True)

    def _status_answer(self) -> str:
        stage = self.relay.progress_caption or "checking DoorDash."
        elapsed = self.relay.busy_elapsed_seconds
        amount, unit = (elapsed // 60, "minute") if elapsed >= 60 else (elapsed, "second")
        return f"Still on it: {stage} {amount} {unit}{'' if amount == 1 else 's'} so far."

    async def _agent_reply(self, text: str, generation: int) -> tuple[str, str | None] | None:
        events = self.agent.turn(text, self._status())
        terminal = None

        async def deltas() -> AsyncIterator[str]:
            nonlocal terminal
            async for event in events:
                if generation != self._generation:
                    return
                if isinstance(event, AskDevin) or event is FALLBACK_REPLY:
                    terminal = event
                    return
                yield event.text

        try:
            async for clause in clauses(deltas()):
                if generation != self._generation:
                    return None
                # clauses() flushes its unfinished tail when deltas() returns.
                if terminal is not None:
                    break
                if not money_safe(clause):
                    return text, "Let me check with DoorDash."
                await self._say_agent(clause)
        finally:
            # On a money-gate handoff or barge-in, release the model's stream now.
            if close := getattr(events, "aclose", None):
                await close()

        if isinstance(terminal, AskDevin):
            return terminal.request, None
        if terminal is FALLBACK_REPLY:
            await self._say_fallback(generation)
        return None

    async def _say_fallback(self, generation: int) -> None:
        if generation == self._generation:
            # The turn failure has already been logged, even if playback also fails.
            with suppress(Exception):
                await self._say_agent(FALLBACK_REPLY.text)

    async def _handle_order_command(self, text: str) -> bool:
        if self.relay.cart_pending:
            checkout = checkout_intent(text)
            if checkout and self.relay.state_payload()["mood"] == "confirm":
                await self._say_agent("Hold the button to order, or say cancel.")
                return True
        else:
            checkout = explicit_checkout_phrase(text)
        if is_cancel(text) or checkout:
            await self.relay.handle_text(text)
            return True
        return False

    async def on_user_text(self, text: str) -> None:
        if self._holding or not text.strip():
            return
        if not re.search(r"[A-Za-z]", text):
            # A transcript with no English letters is a mis-hearing; never send it to DoorDash.
            await self._say_agent("Sorry, I didn't catch that. Try again?")
            return
        generation = self._generation
        try:
            words = " ".join(re.findall(r"\w+(?:'\w+)?", text.casefold().replace("’", "'")))
            if is_stop(text):
                await self._interrupt_speech()
                await self._say_agent("Okay.")
                return
            if words in _STATUS_QUESTIONS and self.relay.busy:
                self._waiting_status_answers += 1
                await self._release_status_answers()
                return
            if await self._handle_order_command(text):
                return
            task = asyncio.create_task(self._agent_reply(text, generation))
            self._agent_tasks.add(task)
            task.add_done_callback(self._agent_tasks.discard)
            handoff = await task
            if handoff is None or generation != self._generation:
                return
            request, ack = handoff
            # The cart may have changed while the front agent was streaming.
            if await self._handle_order_command(request):
                return
            if self.relay.busy:
                await self._say_agent(
                    "DoorDash is still working on your last request. I'll let you know when it's ready."
                )
                return
            if self.relay.cart_pending:
                ack = "Got it, I'll update your order with DoorDash."
            elif ack is None:
                ack = "Got it, let me check with DoorDash."

            relay_task = asyncio.create_task(self.relay.handle_text(request))
            try:
                # Let the change take its place under the relay lock ahead of any hold during speech.
                await asyncio.sleep(0)
                if generation == self._generation:
                    await self._say_agent(ack)
            finally:
                await relay_task
        except asyncio.CancelledError:
            if generation == self._generation or asyncio.current_task().cancelling():
                raise
        except Exception as exc:
            log.warning("Front agent turn failed (%s)", type(exc).__name__)
            await self._say_fallback(generation)

    async def on_relay_progress(self, text: str) -> None:
        self.agent.note_doordash(text)
        now = self._clock()
        if (
            self._holding or self._agent_tasks or self._playing_agent or self._playing_relay
            or self._pending_relay or now - self._last_progress_spoken < _PROGRESS_INTERVAL
        ):
            return
        self._last_progress_spoken = now
        await self._say_agent(text, progress=True)

    async def on_relay_speak(self, msg: dict) -> None:
        speak_id, text = msg["id"], msg["text"]
        self._last_relay = redact_relay_prose(text)
        self.agent.note_doordash(self._last_relay)
        alert = speak_id == self.relay.presentation_id or self.relay.state_payload()["mood"] == "ordered"
        self._pending_relay = (speak_id, text, alert)
        await self._cancel_progress_speech()
        await self._release_relay()

    async def _release_relay(self) -> None:
        if self._holding or self._playing_agent or self._pending_relay is None:
            return
        speak_id, text, alert = self._pending_relay
        self._pending_relay = None
        self._playing_relay.add(speak_id)
        try:
            await self.speech.say(text, source="relay", speak_id=speak_id, alert=alert)
        except BaseException:
            self._playing_relay.discard(speak_id)
            raise

    async def _interrupt_speech(self) -> None:
        self._generation += 1
        for task in self._agent_tasks:
            task.cancel()
        self._playing_agent.clear()
        self._progress_ids.clear()
        self._waiting_status_answers = 0
        self._playing_relay.clear()
        await self.speech.cancel_all()

    async def on_ptt(self, holding: bool) -> None:
        self._holding = holding
        if holding:
            await self._interrupt_speech()
        else:
            await self._release_relay()

    async def on_speech_finished(self, speak_id: int) -> None:
        self._playing_agent.discard(speak_id)
        self._playing_relay.discard(speak_id)
        await self._release_relay()
        await self._release_status_answers()
