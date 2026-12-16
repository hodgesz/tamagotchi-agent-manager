"""A filmed demo on the real beaver, with no cable and no finger: the beaver plays a scripted minute (example chats,
example orders) with its own voice and beep, while a phone films it.

    cd backend && \
        python3 ../scripts/film_demo.py

How it runs:
1. With the USB cable in: a second lab on 8790 (no sources, no DevinDash, nothing real is sent anywhere) takes the
   beaver over the console ("backend <mac>:8790"), and the console's "demo on" lets the lab send taps over Wi-Fi.
2. Unplug the cable: PREROLL seconds later (time to start filming) the story plays. Every scripted tap shows a ring
   where it lands, so the video shows where the "finger" touched.
3. Plug the cable back in: another take waits for the next unplug. Press Ctrl+C (or let TAKES run out) to end: the
   beaver goes back to the lab on 8788 and demo mode goes off.

The chats, repos and restaurants are examples (review_screens.py's); the voice is the Mac voice the beaver always
speaks with; the beep is the beaver's own.
"""
from __future__ import annotations

import asyncio
import glob
import os
import time
import wave

import uvicorn

import record_demo as rd
import review_screens as rs
from device_link import HIDE_BOARD
from watch_serve import SaySpeaker, create_watch_app, ensure_secret

PREROLL = 12.0   # seconds after the cable comes out before the story starts
DRY = os.getenv("FILM_DRY") == "1"  # a rehearsal with the cable in: one take now, the screen captured every second
TAKES = 5
FLIP = 26.0      # when the docs chat has exactly ten minutes of prompt cache left (story time)
TAP = {"yes": (84, 149), "page": (160, 120),
       "pick": (160, 70), "order": (236, 188)}  # where each button is on the 320 x 240 screen (review_screens shots)


def plugged() -> bool:
    return bool(glob.glob("/dev/cu.usbmodem*"))


async def wait_for(condition, poll: float = 0.5) -> None:
    while not condition():
        await asyncio.sleep(poll)


async def relay_speech(device, ws, speaker: SaySpeaker, text: str, sid: int) -> None:
    """A line spoken the way DevinDash's relay speaks it (the cart's total: Order unlocks once it was heard)."""
    name = await speaker.synth(text)
    chunks = []
    if name:
        with wave.open(str(speaker.dir / name)) as w:
            pcm = w.readframes(w.getnframes())
        chunks = [sid.to_bytes(4, "little") + pcm[i:i + 3200] for i in range(0, len(pcm), 3200)]
    await device._send(ws, [{"type": "speak", "id": sid, "text": text, "audio_url": None, "stream": True,
                             "source": "relay", "alert": True}, *chunks, {"type": "speak_end", "id": sid}])


async def take(app, ws) -> None:
    device, watcher, speaker = app.state.device, app.state.watcher, SaySpeaker()
    rd.FLIP = FLIP
    st = rd.Story(time.time())  # no "tasks" on the board: New task is behind a flag (Dec 5), not in the film
    send = lambda frames: device._send(ws, frames)  # noqa: E731
    tap = lambda name: send([{"type": "demo_tap", "x": TAP[name][0], "y": TAP[name][1]}])  # noqa: E731
    t0 = time.monotonic()

    async def at(seconds: float) -> None:
        await asyncio.sleep(max(0.0, t0 + seconds - time.monotonic()))

    await send([rs.CLOSE, st.board()])
    # An agent finishes: its card, and the beaver says so.
    await at(3)
    st.set("codex:1", "finished")
    await send([st.board(card={"agent": "Codex", "title": "Add rate limits to the API", "status": "finished",
                               "state": "finished"})])
    await watcher.say("Codex finished Add rate limits to the API.")
    await at(9)
    await send([st.board()])
    # A question, answered with one tap and its three seconds.
    await at(11)
    st.set("claude:1", "waiting", "All tests pass. Should I commit the fix?")
    await send([st.board(), rs.card("q1", "Fix the login redirect", "All tests pass. Should I commit the fix?",
                                    ["Yes", "No"], key="claude:1")])
    await watcher.say("Claude Code needs you on Fix the login redirect. All tests pass. Should I commit the fix?", True)
    await at(19)
    await tap("yes")
    await at(23)
    st.set("claude:1", "working")
    await send([rs.CLOSE, st.board()])
    # The docs chat has ten minutes of prompt cache left: its row turns orange and the beaver beeps.
    await at(FLIP + 2)
    st.beep += 1
    await send([st.board()])
    # Lunch through DevinDash: the page, a past order, the cart read out, Order.
    await at(FLIP + 7)
    await send([st.board(), {"type": "goto", "view": "hungry"}])
    await at(FLIP + 9.5)
    await tap("page")
    await at(FLIP + 10)
    await send([HIDE_BOARD, rd.food("Sending to Devin", rd.ASKED), rs.state("thinking", "Sending to Devin")])
    await at(FLIP + 11.5)
    await send([rd.food("Looking at your past orders", rd.ASKED, 1), rs.state("thinking", "Looking at your past orders")])
    await at(FLIP + 13.5)
    await send([rs.state("idle", "Which one should I order again?"), rs.ORDERS])
    await at(FLIP + 16)
    await tap("pick")
    await at(FLIP + 19.8)
    await send([rs.CLOSE, rd.food("Sending your choice to Devin", "Copper Spit Rotisserie", 9),
                rs.state("thinking", "Sending to Devin")])
    await at(FLIP + 22)
    await send([rs.CLOSE, rs.CART])
    await relay_speech(device, ws, speaker, rs.CART["caption"], 1_000_000_777)
    await at(FLIP + 31)
    await tap("order")
    await at(FLIP + 34.6)  # right as Order's three seconds end (a real relay answers that fast)
    await send([rd.food("Placing your order", "Copper Spit Rotisserie", 15, "placing"),
                rs.state("thinking", "Placing your order")])
    await at(FLIP + 37.5)
    await send([rs.state("ordered", "Ordered. Arriving in about 35 minutes.", total="$19.85", eta="35 min",
                         store="Copper Spit Rotisserie", reorder_of="Copper Spit Rotisserie")])
    await watcher.say("Ordered. Arriving in about 35 minutes.")
    await at(FLIP + 44)
    await send([rs.state("idle"), rs.CLOSE, st.board()])


async def main() -> None:
    secret = ensure_secret(rs.LAB / "backend" / ".env")
    app = create_watch_app(secret, speaker=SaySpeaker(), usage_file=None, transcripts=None, codex_index=None,
                           codex_sessions=None, state_file=None, devindash_url=None, v1=True, card_seconds=3600,
                           meal_nudge=False, devin_answers=False)
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=rs.PORT, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    device = app.state.device
    home = f"{rs.mac_ip()}:8788"
    fd = rs.open_port()
    try:
        await asyncio.sleep(1.5)
        rs.console(fd, f"backend {rs.mac_ip()}:{rs.PORT}")
        rs.console(fd, "demo on")
        rs.console(fd, "still off")
        if not DRY:
            os.close(fd)
            fd = None
        for _ in range(120):
            if device.has_boards():
                break
            await asyncio.sleep(0.5)
        else:
            raise SystemExit("The beaver did not connect to the filming lab.")
        ws = next(iter(device._boards))
        rd.FLIP = FLIP
        await device._send(ws, [rs.CLOSE, rd.Story(time.time()).board()])  # the first board only sets the beep count
        if DRY:
            shots = rs.LAB / "e2e" / "shots" / "film"
            shots.mkdir(parents=True, exist_ok=True)
            t0 = time.monotonic()

            async def capture() -> None:
                n = 0
                while True:
                    await asyncio.sleep(1.0)
                    try:
                        rs.capture(fd, timeout=3.0).save(shots / f"{n:03d}-{time.monotonic() - t0:05.1f}.png")
                    except TimeoutError:
                        pass
                    n += 1

            catcher = asyncio.create_task(capture())
            await take(app, ws)
            catcher.cancel()
            print("rehearsal done:", shots, flush=True)
            return
        print("READY: unplug the USB cable; the story starts", PREROLL, "s later. Plug it back in for another take.",
              flush=True)
        for n in range(1, TAKES + 1):
            await wait_for(lambda: not plugged())
            print(f"take {n}: cable out, starting in {PREROLL:.0f} s", flush=True)
            await asyncio.sleep(PREROLL)
            if not device.has_boards():
                print("the beaver is not connected: is it on Wi-Fi?", flush=True)
                continue
            ws = next(iter(device._boards))
            await take(app, ws)
            print(f"take {n}: done. Plug the cable back in (another take waits for the next unplug).", flush=True)
            await wait_for(plugged)
    finally:
        if fd is None and plugged():
            await asyncio.sleep(2)
            fd = rs.open_port()
        if fd is not None:
            rs.console(fd, "demo off")
            rs.console(fd, f"backend {home}")  # back to the lab the hooks talk to
            await asyncio.sleep(1)
            os.close(fd)
        else:
            print("The cable is out: plug it in and send 'demo off' and 'backend", home, "' over the console.", flush=True)
        server.should_exit = True
        await serving


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
