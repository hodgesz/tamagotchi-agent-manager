"""DevinDash as one module of the beaver.

The DevinDash server (the repo, unmodified, on its own port) keeps every money rule it has. When you ask the beaver
for food, the lab opens a socket to that server as if it were the device, says your words to it in the Mac's voice,
and from then on relays the device's frames both ways: the cart, the hold-to-order target, the speech. When DevinDash
has been idle for a while, the lab closes that socket and the beaver is back to your agents.

DevinDash's speech ids are shifted by ID_OFFSET on the way to the device, so they never collide with the lab's own.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable

log = logging.getLogger("beaver.devindash")

ID_OFFSET = 1_000_000_000
FRAME_BYTES = 3200  # 100 ms of 16 kHz 16-bit audio; DevinDash takes 20 to 200 ms per frame
MIN_FRAME = 640     # 20 ms
WRAP_UP_EXIT = 3.0  # seconds of idle after a cancel or a placed order before the beaver goes back to the agents
QUESTION_EXIT = 120.0  # DevinDash asked something (or its options are on screen): time to read and choose
# What the repo's server takes from a device (protocol/device.json, client_to_server). Anything else, such as a lab
# firmware frame (menu, choose, row_target...), makes it close the socket (1008) and the order would drop mid-way.
CART_EXIT = 3600  # seconds a cart waits for Order or Cancel before it is discarded (Dec 4: at least an hour)
ACCEPTS = frozenset({"hello", "ptt_start", "ptt_end", "ptt_cancel", "tap", "confirm_hold", "cancel", "speak_done"})
_TO_DEVICE_IDS = {"speak", "speak_end", "speak_cancel"}
_FROM_DEVICE_IDS = {"speak_done", "confirm_hold", "tap", "cancel"}


def to_device(frame: dict | bytes) -> dict | bytes:
    """A DevinDash frame for the device, with its speech id shifted out of the lab's range."""
    if isinstance(frame, bytes):
        if len(frame) < 4:
            return frame
        speak_id = int.from_bytes(frame[:4], "little") + ID_OFFSET
        return speak_id.to_bytes(4, "little") + frame[4:]
    if frame.get("type") in _TO_DEVICE_IDS and isinstance(frame.get("id"), int):
        return {**frame, "id": frame["id"] + ID_OFFSET}
    return frame


def from_device(frame: dict) -> dict | None:
    """A device frame for DevinDash, its id shifted back; None when it answers the lab's own speech instead."""
    if frame.get("type") in _FROM_DEVICE_IDS and isinstance(frame.get("id"), int):
        if frame["id"] < ID_OFFSET:
            return None if frame["type"] in ("speak_done", "confirm_hold") else {k: v for k, v in frame.items() if k != "id"}
        return {**frame, "id": frame["id"] - ID_OFFSET}
    return frame


class DevinDashSession:
    """One device's conversation with DevinDash, from the food request until DevinDash has been idle for a while."""

    def __init__(
        self,
        url: str,
        to_device_frames: Callable[[list[dict | bytes]], Awaitable[None]],
        on_exit: Callable[[], Awaitable[None]],
        *,
        idle_exit: float = 30.0,
        connect: Callable | None = None,
        max_seconds: float = 75 * 60,  # longer than a cart may wait
        question_exit: float = QUESTION_EXIT,
        holding: Callable[[], bool] | None = None,
        notice: Callable[[str], Awaitable[None]] | None = None,
    ):
        """`holding()`: something of DevinDash's is on the screen that waits for you (the food card).
        `notice(text)`: a line said on the beaver once it is back from DevinDash."""
        self._notice = notice
        self._pending_turn: list | None = None  # a push-to-talk turn not yet known to be speech (see from_device)
        self._question_exit = question_exit
        self._holding = holding
        self._caption = ""
        self._started = time.monotonic()
        self._max = max_seconds
        self._url = url
        self._send_device = to_device_frames
        self._on_exit = on_exit
        self._idle_exit = idle_exit
        self._connect = connect
        self._ws = None
        self._tasks: list[asyncio.Task] = []
        self._mood = "idle"
        self._last = time.monotonic()
        self._closed = False
        self._first: dict | None = None  # DevinDash's state when this socket opened (its server sends it first)
        self._first_seen = asyncio.Event()
        # After a cancel or a placed order nothing more is coming: hand the beaver back soon after DevinDash idles.
        self._wrapping_up = False

    async def open(self) -> bool:
        try:
            if self._connect is None:
                import websockets
                self._connect = websockets.connect
            self._ws = await asyncio.wait_for(self._connect(self._url, max_size=None, proxy=None), 5)
            await self._ws.send(json.dumps({"type": "hello", "stream": True}))
        except Exception as exc:
            log.warning("DevinDash unreachable (%s)", type(exc).__name__)
            return False
        self._tasks = [asyncio.create_task(self._pump()), asyncio.create_task(self._watch_idle())]
        return True

    async def say(self, turn: int, pcm: bytes) -> None:
        """Hand DevinDash the request as one push-to-talk turn of audio."""
        self._last = time.monotonic()
        await self._ws.send(json.dumps({"type": "ptt_start", "turn": turn}))
        for i in range(0, len(pcm), FRAME_BYTES):
            chunk = pcm[i:i + FRAME_BYTES]
            if len(chunk) < MIN_FRAME:
                chunk += b"\x00" * (MIN_FRAME - len(chunk))
            await self._ws.send(chunk)
        await self._ws.send(json.dumps({"type": "ptt_end", "turn": turn}))

    def touch(self) -> None:
        """You did something DevinDash does not see (the lab's food card took it): this session is not idle."""
        self._last = time.monotonic()

    async def first_state(self, timeout: float) -> dict | None:
        """DevinDash's state when this socket opened, once the device has it too; None when none came in `timeout`
        seconds or the socket ended first."""
        try:
            await asyncio.wait_for(self._first_seen.wait(), timeout)
        except asyncio.TimeoutError:
            return None
        return self._first

    async def from_device(self, frame: dict | bytes) -> None:
        if self._ws is None or self._closed:
            return
        self._last = time.monotonic()
        # A tap on the beaver is a ptt_start, maybe 0.1 s of sound, then a ptt_cancel. DevinDash takes a ptt_start as
        # you starting to speak, and cancels the request it is working on (Dec 4: a tap 5 s after "reorder my usual
        # lunch" and the request was gone; later the same day a tap that carried 0.1 s of sound killed the live
        # request on its way to Devin). So a whole turn waits here: only one that ends in ptt_end (you let go after
        # speaking) reaches DevinDash; a turn that ends in ptt_cancel is dropped, sound and all, and the request goes on.
        if isinstance(frame, dict) and frame.get("type") == "ptt_start":
            self._pending_turn = [frame]
            return
        if self._pending_turn is not None:
            if isinstance(frame, bytes):
                self._pending_turn.append(frame)
                return
            if frame.get("type") == "ptt_cancel":
                self._pending_turn = None
                return
            if frame.get("type") == "ptt_end":
                start, *sound = self._pending_turn
                self._pending_turn = None
                await self._ws.send(json.dumps(from_device(start) or start))
                for chunk in sound:
                    await self._ws.send(chunk)
        if isinstance(frame, dict):
            if frame.get("type") not in ACCEPTS:
                log.info("not for DevinDash, kept back: %s", str(frame.get("type"))[:20])
                return
            if frame.get("type") == "cancel":
                self._wrapping_up = True
            frame = from_device(frame)
            if frame is None:
                return
            await self._ws.send(json.dumps(frame))
        else:
            await self._ws.send(frame)

    async def _pump(self) -> None:
        try:
            async for raw in self._ws:
                frame = raw if isinstance(raw, bytes) else json.loads(raw)
                if isinstance(frame, dict) and frame.get("type") == "state":
                    self._mood = frame.get("mood", self._mood)
                    self._caption = frame.get("caption") or ""
                    if self._mood == "ordered":
                        self._wrapping_up = True
                self._last = time.monotonic()
                await self._send_device([to_device(frame)])
                if isinstance(frame, dict) and frame.get("type") == "state" and not self._first_seen.is_set():
                    self._first = frame
                    self._first_seen.set()
        except Exception as exc:
            log.info("DevinDash socket ended (%s)", type(exc).__name__)
        await self.close()

    async def _watch_idle(self) -> None:
        while not self._closed:
            await asyncio.sleep(1)
            if self._wrapping_up:
                limit = min(WRAP_UP_EXIT, self._idle_exit)
            elif (self._mood == "idle" and self._caption) or (self._holding is not None and self._holding()):
                limit = max(self._idle_exit, self._question_exit)  # a question waits for you, not 30 seconds
            else:
                limit = self._idle_exit
            quiet = time.monotonic() - self._last > limit
            if self._mood == "confirm" and time.monotonic() - self._last > CART_EXIT:
                # A cart nobody touches for 2 minutes is discarded (round-2 user test, Dec 3: it held the beaver for
                # up to 15 minutes, Order still live on a stale cart, every agent card hidden behind it).
                log.info("DevinDash: cart untouched for %d s, discarded", CART_EXIT)
                try:
                    await self._ws.send(json.dumps({"type": "cancel"}))
                except Exception:
                    pass
                await self.close()  # back to the agents first: the line is said on the beaver, not into DevinDash
                if self._notice is not None:
                    await self._notice("Cancelled. No answer in an hour. Nothing was ordered.")
                return
            if (self._mood in ("idle", "error") and quiet) or time.monotonic() - self._started > self._max:
                log.info("DevinDash done (mood %s): back to the agents", self._mood)
                await self.close()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._first_seen.set()  # nobody waits for a first state that cannot come
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:
                task.cancel()
        try:
            await self._ws.close()
        except Exception:
            pass
        await self._on_exit()
