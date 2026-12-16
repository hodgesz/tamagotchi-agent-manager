"""A scripted minute on the real beaver, recorded frame by frame over USB (Dec 4: the post's video).

    cd backend && \
        python3 ../scripts/record_demo.py

Like review_screens.py: a second lab on 8790 with no sources sends the beaver the same messages the real lab sends
(example chats, restaurants and prices), and the console's "tap" is the finger. Every frame is the beaver's own screen
("shot", about 4 a second); nothing is drawn on top here. Writes e2e/shots/demo/frames/NNNN.png and
e2e/shots/demo/recording.json (each frame's time, the taps, the captions, the sounds), which
blog-draft/make_video_v8.py turns into the video. The beaver goes back to the lab on 8788 at the end.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time

import uvicorn

import review_screens as rs
from device_link import HIDE_BOARD, device_board
from idle_views import idle_board, recent_orders
from watch_serve import create_watch_app, ensure_secret

OUT = rs.LAB / "e2e" / "shots" / "demo"
URGENCY = {"waiting": 0, "error": 1, "working": 2, "finished": 3}  # the Watcher's row order (watch.py)
FLIP = 25.5   # when the docs chat has exactly ten minutes of prompt cache left
END = 56.0
ASKED = "Your past orders"  # device_link.FOOD_OPEN_SHOWN: what the working screen says after a tap on the DevinDash page
PAST = [{"restaurant": "Copper Spit Rotisserie", "items": "1x Chicken salad, no cheese, extra onions", "last": "Nov 21"},
        {"restaurant": "Pho Lantern", "items": "1x Chicken pho, no cilantro, extra lime", "last": "Nov 14"},
        {"restaurant": "Leaf & Grain", "items": "1x Grain bowl, add avocado, dressing on the side", "last": "Nov 7"}]


class Story:
    """The four example chats, and the board the lab would send for them right now."""

    def __init__(self, base: float):
        self.s = {
            "devin:1": {"state": "working", "since": base - 630, "name": "Migrate billing to Stripe", "tag": "API",
                        "agent": "Devin", "repo": "billing-api"},
            "claude:1": {"state": "working", "since": base - 380, "name": "Fix the login redirect", "tag": "WEB",
                         "agent": "Claude Code", "repo": "web-app"},
            "codex:1": {"state": "working", "since": base - 745, "name": "Add rate limits to the API", "tag": "API",
                        "agent": "Codex", "repo": "billing-api"},
            # Finished 49.6 minutes before the start: FLIP seconds in, its hour of cache has ten minutes left.
            "claude:2": {"state": "finished", "since": base - 3000 + FLIP, "name": "Write the release notes for v2.4",
                         "tag": "DOCS", "agent": "Claude Code", "repo": "docs"},
        }
        self.beep = 0

    def set(self, sid: str, state: str, detail: str = "") -> None:
        self.s[sid].update(state=state, since=time.time(), detail=detail)

    def board(self, card: dict | None = None) -> dict:
        now = time.time()
        rows = sorted(({"id": k, **v} for k, v in self.s.items()), key=lambda r: (URGENCY[r["state"]], r["since"]))
        waiting = sum(r["state"] == "waiting" for r in rows)
        usage = {"window": "five hour", "used": 48, "week": 31, "fable": 22, "stale": False, "resets_at": now + 4200,
                 "week_resets_at": now + 4 * 86400, "fable_resets_at": now + 4 * 86400,
                 "tones": {"used": "normal", "week": "good", "fable": "good"}}
        snap = {"sessions": rows, "card": card, "agent_time": {"busy": 3 * 3600 + 25 * 60, "peak": 3}, "usage": usage,
                "codex_usage": {"items": [{"label": "5h", "pct": 12, "tone": "normal"}, {"label": "wk", "pct": 9, "tone": "good"}]},
                "devin_usage": {"used": 41.5, "unit": "acu", "limit": None, "resets_at": now + 20 * 86400, "stale": False},
                "now": now, "caption": f"{waiting} needs you" if waiting else "working", "focus": False, "muted": False,
                "orders_test": False, "beep": self.beep}
        snap["idle"] = idle_board(snap, now=now, local=time.localtime,
                                  codex_windows=[{"label": "5h", "used": 12.0, "resets_at": now + 9000},
                                                 {"label": "wk", "used": 9.0, "resets_at": now + 5 * 86400}],
                                  last_order={"items": [{"name": "Chicken salad, no cheese, extra onions", "quantity": 1}],
                                              "store": "Copper Spit Rotisserie"},
                                  v1=True, food_first=False, food_recent=recent_orders(PAST))
        return device_board(snap)


def food(step: str, asked: str, elapsed: int = 0, phase: str = "working") -> dict:
    return {"type": "food", "asked": asked, "step": step, "phase": phase, "elapsed": elapsed}


def script(st: Story) -> list[tuple]:
    """(seconds, kind, payload): "send" a function that returns the frames, "tap" (x, y) on the 320x240 screen,
    "caption" the line over the device in the video, "sound" a voice line or the cache beep (added to the video's
    sound track: the lab makes no sound here, the beaver's own beep is real)."""
    def finished():
        st.set("codex:1", "finished")
        return [st.board(card={"agent": "Codex", "title": "Add rate limits to the API", "status": "finished", "state": "finished"})]

    def question():
        st.set("claude:1", "waiting", "All tests pass. Should I commit the fix?")
        return [st.board(), rs.card("q1", "Fix the login redirect", "All tests pass. Should I commit the fix?", ["Yes", "No"])]

    def answered():
        st.set("claude:1", "working")
        return [rs.CLOSE, st.board()]

    def permission():
        st.set("claude:1", "waiting", "It wants to run npm run db:migrate")
        return [st.board(), rs.card("p1", "Fix the login redirect", "Allow it? Run: npm run db:migrate", ["Yes", "No"],
                                    other=False, left_ms=30000)]

    def cache():
        st.beep += 1  # the lab's count goes up: the beaver beeps once (cache_watch.CacheBeep)
        return [st.board()]

    reading = 1_000_000_777  # DevinDash's ids: the beaver takes the cart's reading only from it (as in review_screens)
    return [
        (0.0, "caption", "every agent on one screen"),
        (0.0, "send", lambda: [rs.CLOSE, st.board()]),
        (4.2, "caption", "it says so when one finishes"),
        (4.2, "send", finished),
        (4.5, "sound", "Codex finished Add rate limits to the API."),
        (8.0, "send", lambda: [st.board()]),
        (9.8, "caption", "a question arrives with its context"),
        (9.8, "send", question),
        (12.6, "caption", "one tap, three seconds to undo"),
        (12.6, "tap", (84, 149)),
        (16.2, "send", answered),
        (17.6, "caption", "a permission shows the exact command"),
        (17.6, "send", permission),
        (20.4, "caption", "answered from my desk"),
        (20.4, "tap", (84, 149)),
        (24.0, "send", answered),
        (FLIP, "caption", "ten minutes of cache left: one beep"),
        (FLIP, "send", cache),
        (FLIP + 0.1, "sound", "beep"),
        (30.0, "caption", "a Devin bot on the same device"),
        (30.0, "send", lambda: [st.board(), {"type": "goto", "view": "hungry"}]),
        (32.4, "tap", (160, 120)),
        (32.8, "caption", "Devin looks through my past orders"),
        # As device_link._start_dash: the working screen's facts first, then the state; DevinDash's first step follows.
        (32.8, "send", lambda: [HIDE_BOARD, food("Sending to Devin", ASKED), rs.state("thinking", "Sending to Devin")]),
        (34.1, "send", lambda: [food("Looking at your past orders", ASKED, 1),
                                rs.state("thinking", "Looking at your past orders")]),
        (36.2, "caption", "only what I had before"),
        (36.2, "send", lambda: [rs.state("idle", "Which one should I order again?"), rs.ORDERS]),
        (38.6, "tap", (160, 70)),
        (42.1, "caption", "Devin rebuilds the cart"),
        (42.1, "send", lambda: [rs.CLOSE, food("Sending your choice to Devin", "Copper Spit Rotisserie", 9),
                                rs.state("thinking", "Sending to Devin")]),
        (44.6, "caption", "nothing is ordered until I confirm the total"),
        (44.6, "send", lambda: [rs.CLOSE, rs.CART]),
        (45.1, "send", lambda: [{"type": "speak", "id": reading, "text": rs.CART["caption"], "audio_url": None,
                                 "stream": True, "source": "relay", "alert": True},
                                *[reading.to_bytes(4, "little") + bytes(3200) for _ in range(5)],
                                {"type": "speak_end", "id": reading}]),
        (47.6, "tap", (236, 188)),
        # After Order the relay says "Placing ..." while Devin checks out (food_options: phase "placing").
        (50.95, "caption", "Devin places the order"),
        (50.95, "send", lambda: [food("Placing your order", "Copper Spit Rotisserie", 15, "placing"),
                                 rs.state("thinking", "Placing your order")]),
        (53.3, "caption", "ordered"),
        (53.3, "send", lambda: [rs.state("ordered", "Ordered. Arriving in about 35 minutes.", total="$19.85", eta="35 min",
                                         store="Copper Spit Rotisserie", reorder_of="Copper Spit Rotisserie")]),
    ]


async def main() -> None:
    shutil.rmtree(OUT, ignore_errors=True)
    (OUT / "frames").mkdir(parents=True)
    secret = ensure_secret(rs.LAB / "backend" / ".env")
    app = create_watch_app(secret, usage_file=None, transcripts=None, codex_index=None, codex_sessions=None,
                           state_file=None, devindash_url=None, v1=True, card_seconds=3600, meal_nudge=False,
                           devin_answers=False)
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=rs.PORT, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    device = app.state.device
    fd = rs.open_port()
    home = f"{rs.mac_ip()}:8788"
    log = {"frames": [], "taps": [], "captions": [], "sounds": []}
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
        st = Story(time.time() + 2.5)
        await device._send(ws, [rs.CLOSE, st.board()])  # the first board only sets the beep count: no beep
        await asyncio.sleep(2.5)
        events, k, images = script(st), 0, []
        t0 = time.monotonic()
        while (now := time.monotonic() - t0) < END:
            while k < len(events) and events[k][0] <= now:
                at, kind, payload = events[k]
                k += 1
                if kind == "send":
                    await device._send(ws, payload())
                    # "shot" holds the beaver's loop for 0.2 s: taken between two messages of one send, it would show a
                    # half-updated screen for far longer than the eye ever sees it. Let the whole send land first.
                    await asyncio.sleep(0.25)
                elif kind == "tap":
                    rs.console(fd, f"tap {payload[0]} {payload[1]}")
                    log["taps"].append({"t": round(time.monotonic() - t0, 3), "x": payload[0], "y": payload[1]})
                elif kind == "caption":
                    log["captions"].append({"t": at, "text": payload})
                else:
                    log["sounds"].append({"t": at, "what": payload})
            asked = time.monotonic() - t0
            try:
                images.append((asked, rs.capture(fd, timeout=3.0)))
            except TimeoutError:
                pass
            await asyncio.sleep(0.01)  # the lab's own tasks (the beaver's messages) get their turn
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
