"""The post's video, take two: the same kind of recording as record_demo.py (the real beaver's screen over USB, a
stand-in lab on 8790 sending the messages the real lab sends, the console's "tap" as the finger), in the order the
video tells it: an agent finishes, the list, a question answered with a tap, an open question answered by voice, the
cache warning, and lunch through DevinDash.

    cd backend && \
        python3 ../scripts/record_story.py

Writes e2e/shots/story/frames/NNNN.png and recording.json: each frame's time, the taps, the sounds, and "marks", the
moment each beat really happened, which blog-draft/make_video_v9.py cuts by. The console cannot hold a finger down, so
the spoken answer is shown the way the post's animation shows it: a tap on Hold to reply opens the talk screen, then
the words arrive as the draft the lab sends after you speak.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time

import uvicorn

import record_demo as rd
import review_screens as rs
from device_link import HIDE_BOARD
from watch_serve import create_watch_app, ensure_secret

OUT = rs.LAB / "e2e" / "shots" / "story"
FLIP = 28.5   # when the docs chat has exactly ten minutes of prompt cache left
END = 56.2


def script(st: rd.Story) -> list[tuple]:
    """(seconds, kind, payload, mark)."""
    def finished():
        st.set("codex:1", "finished")
        return [st.board(card={"agent": "Codex", "title": "Add rate limits to the API", "status": "finished", "state": "finished"})]

    def question():
        st.set("claude:1", "waiting", "All tests pass. Should I commit the fix?")
        return [st.board(), rs.card("q1", "Fix the login redirect", "All tests pass. Should I commit the fix?", ["Yes", "No"])]

    def open_question():
        st.set("claude:1", "waiting", "What should I work on next?")
        return [st.board(), rs.card("q2", "Fix the login redirect", "What should I work on next?", [], other_label="Reply")]

    def draft():  # what the lab sends once it has transcribed your words
        return [rs.card("d1", "Your words for Fix the login redirect", "Also add a test for the expired session case.",
                        ["Send", "Delete"], compact=True, other_label="Redo")]

    def answered():
        st.set("claude:1", "working")
        return [rs.CLOSE, st.board()]

    def cache():
        st.beep += 1  # the lab's count goes up: the beaver beeps once (cache_watch.CacheBeep)
        return [st.board()]

    reading = 1_000_000_777  # DevinDash's ids: the beaver takes the cart's reading only from it (as in review_screens)
    asked = "Copper Spit Rotisserie"
    return [
        (0.0, "send", lambda: [rs.CLOSE, st.board()], None),
        (2.0, "send", finished, "finished"),
        (2.3, "sound", "Codex finished Add rate limits to the API.", None),
        (6.0, "send", lambda: [st.board()], "list"),
        (8.5, "send", question, "question"),
        (11.2, "tap", (84, 149), "tapYes"),
        (14.65, "send", answered, None),
        (16.0, "send", open_question, "open"),
        (18.6, "tap", (160, 183), "tapTalk"),
        (20.8, "send", draft, "draft"),
        (23.4, "tap", (262, 168), "tapSend"),
        (26.85, "send", answered, None),
        (FLIP, "send", cache, "flip"),
        (FLIP + 0.1, "sound", "beep", None),
        (31.5, "send", lambda: [st.board(), {"type": "goto", "view": "hungry"}], "page"),
        (33.4, "tap", (160, 120), "tapPage"),
        (33.8, "send", lambda: [HIDE_BOARD, rd.food("Sending to Devin", rd.ASKED), rs.state("thinking", "Sending to Devin")], None),
        (35.0, "send", lambda: [rd.food("Looking at your past orders", rd.ASKED, 1),
                                rs.state("thinking", "Looking at your past orders")], None),
        (36.6, "send", lambda: [rs.state("idle", "Which one should I order again?"), rs.ORDERS], "orders"),
        (39.2, "tap", (160, 70), "tapPick"),
        (42.65, "send", lambda: [rs.CLOSE, rd.food("Sending your choice to Devin", asked, 9),
                                 rs.state("thinking", "Sending to Devin")], None),
        (44.6, "send", lambda: [rs.CLOSE, rs.CART], "cart"),
        (45.1, "send", lambda: [{"type": "speak", "id": reading, "text": rs.CART["caption"], "audio_url": None,
                                 "stream": True, "source": "relay", "alert": True},
                                *[reading.to_bytes(4, "little") + bytes(3200) for _ in range(5)],
                                {"type": "speak_end", "id": reading}], None),
        (47.8, "tap", (236, 188), "tapOrder"),
        (51.15, "send", lambda: [rd.food("Placing your order", asked, 15, "placing"),
                                 rs.state("thinking", "Placing your order")], None),
        (53.4, "send", lambda: [rs.state("ordered", "Ordered. Arriving in about 35 minutes.", total="$19.85", eta="35 min",
                                         store="Copper Spit Rotisserie", reorder_of="Copper Spit Rotisserie")], "ordered"),
    ]


async def main() -> None:
    shutil.rmtree(OUT, ignore_errors=True)
    (OUT / "frames").mkdir(parents=True)
    rd.FLIP = FLIP  # Story reads it for the docs chat's age
    secret = ensure_secret(rs.LAB / "backend" / ".env")
    app = create_watch_app(secret, usage_file=None, transcripts=None, codex_index=None, codex_sessions=None,
                           state_file=None, devindash_url=None, v1=True, card_seconds=3600, meal_nudge=False,
                           devin_answers=False)
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=rs.PORT, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    device = app.state.device
    fd = rs.open_port()
    home = f"{rs.mac_ip()}:8788"
    log = {"frames": [], "taps": [], "sounds": [], "marks": {}}
    try:
        await asyncio.sleep(1.5)
        rs.console(fd, f"backend {rs.mac_ip()}:{rs.PORT}")
        for _ in range(120):
            if device.has_boards():
                break
            await asyncio.sleep(0.5)
        else:
            raise SystemExit("The beaver did not connect to the recording lab.")
        ws = next(iter(device._boards))
        rs.console(fd, "still off")  # long lines slide, as on the desk
        st = rd.Story(time.time() + 2.5)
        await device._send(ws, [rs.CLOSE, st.board()])  # the first board only sets the beep count: no beep
        await asyncio.sleep(2.5)
        events, k, images = script(st), 0, []
        t0 = time.monotonic()
        while (now := time.monotonic() - t0) < END:
            while k < len(events) and events[k][0] <= now:
                at, kind, payload, mark = events[k]
                k += 1
                if mark:
                    log["marks"][mark] = round(time.monotonic() - t0, 3)
                if kind == "send":
                    await device._send(ws, payload())
                    await asyncio.sleep(0.25)  # the whole send lands before the next "shot" (see record_demo.py)
                elif kind == "tap":
                    rs.console(fd, f"tap {payload[0]} {payload[1]}")
                    log["taps"].append({"t": round(time.monotonic() - t0, 3), "x": payload[0], "y": payload[1]})
                else:
                    log["sounds"].append({"t": at, "what": payload})
            asked_at = time.monotonic() - t0
            try:
                images.append((asked_at, rs.capture(fd, timeout=3.0)))
            except TimeoutError:
                pass
            await asyncio.sleep(0.01)
        await device._send(ws, [rs.CLOSE, st.board()])
        for n, (at, image) in enumerate(images):
            image.save(OUT / "frames" / f"{n:04d}.png")
            log["frames"].append({"t": round(at, 3), "file": f"frames/{n:04d}.png"})
        log["seconds"] = END
        (OUT / "recording.json").write_text(json.dumps(log, indent=1))
        print(len(images), "frames in", END, "s ->", OUT, flush=True)
    finally:
        rs.console(fd, f"backend {home}")  # back to the lab the hooks talk to
        await asyncio.sleep(1)
        os.close(fd)
        server.should_exit = True
        await serving


if __name__ == "__main__":
    asyncio.run(main())
