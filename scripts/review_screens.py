"""Every v1 screen on the real beaver, with example data, saved as PNGs (Dec 4: the test page and the post).

    cd backend && \
        python3 ../scripts/review_screens.py [out_dir]

The beaver must be on USB and on the same Wi-Fi. The lab on port 8788 keeps running for the Claude hooks: this script
serves a second lab on 8790 with no sources (no chats, no Devin, no DevinDash), points the beaver at it over USB for the
shots, then points it back at 8788. Every screen comes from the same messages the lab sends; the names, restaurants
and prices are examples (the DevinDash ones are the replay demo's).
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import uvicorn

LAB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB / "scripts"))
from screen_shot import capture, open_port  # noqa: E402

from device_link import HIDE_BOARD, device_board, task_choice  # noqa: E402
from food_options import REFUSED  # noqa: E402
from idle_views import idle_board  # noqa: E402
from watch_serve import create_watch_app, ensure_secret  # noqa: E402

PORT = 8790
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else LAB / "e2e" / "shots" / "review"
CLOSE = {"type": "choice", "id": None}


def mac_ip() -> str:
    for iface in ("en0", "en1"):
        ip = subprocess.run(["ipconfig", "getifaddr", iface], capture_output=True, text=True).stdout.strip()
        if ip:
            return ip
    raise SystemExit("No Wi-Fi address on this Mac.")


def console(fd: int, line: str) -> None:
    os.write(fd, (line + "\n").encode())


def board(now: float, *, card: dict | None = None, food_first: bool = True, waiting: bool = True,
          cache: bool = False, five: bool = False, tasks: tuple = ()) -> dict:
    """The main board. `waiting=False`: nobody needs you (a new needs-you takes the beaver back to the board).
    `cache=True`: the docs chat finished 52 minutes ago, so its row shows the prompt cache's last minutes.
    `five=True`: a fifth chat, in Codex, named like the Claude Code one: one-line rows, told apart by their logos.
    `tasks`: the agents a new task may go to (voice tasks on): the New task button with its plus, under the beaver."""
    sessions = [
        {"id": "devin:1", "state": "waiting" if waiting else "working", "since": now - 240, "name": "Migrate billing to Stripe", "tag": "API",
         "agent": "Devin", "repo": "billing-api", "detail": "Should I open the pull request?"},
        {"id": "claude:1", "state": "working", "since": now - 600, "name": "Fix the login redirect", "tag": "WEB",
         "agent": "Claude Code", "repo": "web-app"},
        {"id": "codex:1", "state": "finished", "since": now - 120, "name": "Add rate limits to the API", "tag": "API",
         "agent": "Codex", "repo": "billing-api"},
        {"id": "claude:2", "state": "finished" if cache else "working", "since": now - (3120 if cache else 1500),
         "name": "Write the release notes for v2.4", "tag": "DOCS", "agent": "Claude Code", "repo": "docs"},
    ]
    if five:
        sessions.append({"id": "codex:2", "state": "working", "since": now - 300, "name": "Fix the login redirect tests",
                         "tag": "WEB", "agent": "Codex", "repo": "web-app"})
    usage = {"window": "five hour", "used": 48, "week": 31, "fable": 22, "stale": False, "resets_at": now + 4200,
             "week_resets_at": now + 4 * 86400, "fable_resets_at": now + 4 * 86400,
             "tones": {"used": "normal", "week": "good", "fable": "good"}}
    snap = {"sessions": sessions, "card": card, "agent_time": {"busy": 3 * 3600 + 25 * 60, "peak": 3}, "usage": usage,
            "codex_usage": {"items": [{"label": "5h", "pct": 12, "tone": "normal"}, {"label": "wk", "pct": 9, "tone": "good"}]},
            "now": now, "caption": "1 needs you" if waiting else "3 working", "focus": False, "muted": False,
            "orders_test": False,  # no "Test, no charge" pill in shots for the post and the test page (Dec 4)
            "devin_usage": {"used": 41.5, "unit": "acu", "limit": None, "resets_at": now + 20 * 86400, "stale": False},
            "tasks": list(tasks)}
    snap["idle"] = idle_board(snap, now=now, local=time.localtime,
                              codex_windows=[{"label": "5h", "used": 12.0, "resets_at": now + 9000},
                                             {"label": "wk", "used": 9.0, "resets_at": now + 5 * 86400}],
                              last_order={"items": [{"name": "Chicken salad, no cheese, extra onions", "quantity": 1}],
                                          "store": "Copper Spit Rotisserie"},
                              v1=True, food_first=food_first)
    return device_board(snap)


def card(cid: str, title: str, question: str, options: list[str], agent: str = "Claude Code", **extra) -> dict:
    return {"type": "choice", "id": cid, "agent": agent, "title": title, "question": question, "options": options,
            "other": True, **extra}


def state(mood: str, caption: str = "", **cart) -> dict:
    out = {"type": "state", "mood": mood, "caption": caption, "items_count": 0, "total": None, "eta": None, "store": None,
           "items": [], "dry_run": False}  # what a real order looks like: no test pill, no "Test only"
    out.update(cart)
    return out


LONG = ("Also add a test for the expired session case, and make sure the redirect keeps the page the person was on, "
        "including the query string, then run the whole auth suite and tell me if anything else in the login flow "
        "depends on the old cookie name before you commit.")
ORDERS = card("food:demo", "Order again", "Which one should I order again?",
              ["Copper Spit Rotisserie", "Pho Lantern", "Leaf & Grain", "Not now"], agent="DevinDash",
              details=["Chicken salad, no cheese, extra onions", "Chicken pho, no cilantro, extra lime",
                       "Grain bowl, add avocado, dressing on the side", ""],
              prices=["$16.40", "$15.75", "$13.90", ""], dates=["Nov 21", "Nov 14", "Nov 7", ""], style="reorder",
              other=False)
# The New task flow (Dec 5 design): every agent offered, and the confirmation of a Devin task, as the lab sends it.
AGENTS = ("claude", "codex", "devin")
DEVIN_TASK = task_choice({"id": "start-7-12", "kind": "start", "agent": "Devin", "alias": "web-app", "cancel": "Cancel",
                          "question": "Devin in web-app, up to 2 ACUs, asked not to push: Investigate why signup emails "
                                      "bounce in web-app."}, None)
CART = state("confirm", "Same chicken salad from Copper Spit Rotisserie, to Home. $19.85 with tip.", items_count=1,
             items=["1x Chicken salad"], total="$19.85", eta="35 min", store="Copper Spit Rotisserie", address="Home",
             reorder_of="Copper Spit Rotisserie", reorder_ref="Nov 21",
             reorder_items=["1x Chicken salad (no cheese, extra onions)"])


def screens(now: float) -> list[tuple]:
    """(name, frames[, taps]): the frames take the beaver from the last screen to this one, then each tap (x, y) is a
    finger on the screen (the console's "tap"), for what only a touch opens. A name of None takes no picture."""
    main = board(now)
    chat = "claude:1"  # an agent's question names its chat's row ("key"): its card has Later, top right
    return [
        ("01-main", [CLOSE, main]),
        ("22-cache-warning", [board(now, waiting=False, cache=True)]),
        ("23-main-five-agents", [board(now, five=True)]),  # one-line rows: each chat's agent logo after its mark
        # New task: the button (a plus) under the beaver, with "1 needs you" beside it, then with nobody waiting.
        ("24-main-new-task", [board(now, tasks=AGENTS)]),
        ("25-main-new-task-quiet", [board(now, waiting=False, tasks=AGENTS)]),
        ("26-new-task-agents", [], [(82, 43)]),  # a tap on New task: who should do it, one talk button per agent
        ("27-new-task-talk-devin", [], [(160, 206)]),  # a quick tap on Devin: "Your task goes to Devin" and an example
        (None, [], [(160, 120), (270, 20)]),  # back to the agents, then Close: the list again
        ("28-new-task-devin-card", [DEVIN_TASK]),  # after speaking: the card to confirm, Start, Cancel and Redo
        (None, [CLOSE]),
        ("02-finished-card", [board(now, card={"agent": "Codex", "title": "Add rate limits to the API",
                                               "status": "finished", "state": "finished"})]),
        ("03-question-yes-no", [main, card("q1", "Fix the login redirect", "All tests pass. Should I commit the fix?",
                                           ["Yes", "No"], key=chat)]),
        ("03b-talk-screen", [], [(160, 208)]),  # a quick tap on the talk button
        # A tap on Yes: the question stays, the ring counts in Yes, "Tap anywhere to undo" where the talk button was.
        ("03c-yes-undo", [card("q1b", "Fix the login redirect", "All tests pass. Should I commit the fix?",
                               ["Yes", "No"], key=chat)], [(84, 148)]),
        (None, [], [(160, 60)]),  # a touch undoes it (had it run out, this lab ignores the answer: no chat waits)
        ("04-open-question", [card("q2", "Fix the login redirect", "What should I work on next?", [],
                                   other_label="Reply", key=chat)]),
        ("05-permission-yes", [card("p1", "Fix the login redirect", "Allow it to run git status?", ["Yes", "No"],
                                    other=False, key=chat)]),
        ("05b-permission-deadline", [card("p3", "Fix the login redirect", "Allow it? Run: npm run db:migrate",
                                          ["Yes", "No"], other=False, left_ms=24000, key=chat)]),
        ("06-permission-on-mac", [card("p2", "Fix the login redirect", "Allow it? Edit src/auth/login.ts: replace "
                                       "\"res.redirect('/')\" with \"res.redirect(next || '/')\"; replace \"const next = "
                                       "null\" with \"const next = safeNext(req.query.next)\"", ["Yes", "No"], other=False,
                                       key=chat)]),
        ("07-draft", [card("d1", "Your words for Fix the login redirect",
                           "Also add a test for the expired session case.", ["Send", "Delete"], compact=True,
                           other_label="Redo")]),
        ("08-draft-long", [card("d2", "Your words for Fix the login redirect", LONG, ["Send", "Delete"],
                                compact=True, other_label="Redo")]),
        ("09-control-center", [card("m1", "Control center", "", ["Mute", "Usage", "DevinDash"],
                                    agent="Busy Beaver", other=False, dismissable=True, instant=True)]),
        # A quick tap on a chat: the finished Codex one, so its panel has Open on Mac, Hide and Close.
        ("20-chat-panel", [CLOSE, board(now, waiting=False)], [(160, 124)]),
        ("21-talk-for-a-chat", [], [(160, 160)]),  # a quick tap on its Hold to reply
        (None, [], [(160, 100), (160, 40)]),  # back to the panel, then a touch outside its buttons closes it
        ("11-limits", [CLOSE, board(now, waiting=False), {"type": "goto", "view": "limits"}]),
        ("12-devindash-first-use", [CLOSE, board(now, waiting=False), {"type": "goto", "view": "hungry"}]),
        ("13-devindash-after-first-use", [board(now, food_first=False, waiting=False),
                                         {"type": "goto", "view": "hungry"}]),
        ("14-devindash-draft", [card("d3", "Your words for DevinDash", "My usual lunch", ["Send", "Delete"],
                                     agent="DevinDash", compact=True, other_label="Redo")]),
        ("15-devindash-working", [CLOSE, HIDE_BOARD, state("thinking", "Looking at your past orders"),
                                  {"type": "food", "asked": "My usual lunch", "step": "Looking at your past orders",
                                   "phase": "working", "elapsed": 14}]),
        ("16-devindash-past-orders", [state("idle", "Which one should I order again?"), ORDERS]),
        ("17-devindash-cart", [CLOSE, CART]),
        ("18-devindash-ordered", [state("ordered", "Ordered. Arriving in about 35 minutes.", total="$19.85", eta="35 min",
                                            store="Copper Spit Rotisserie", reorder_of="Copper Spit Rotisserie")]),
        ("19-devindash-new-order-refused", [state("idle", REFUSED),
                                            card("r1", "Order again", REFUSED, ["OK"], agent="DevinDash",
                                                 style="refused", other=False)]),
    ]


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    secret = ensure_secret(LAB / "backend" / ".env")
    app = create_watch_app(secret, usage_file=None, transcripts=None, codex_index=None, codex_sessions=None,
                           state_file=None, devindash_url=None, v1=True, card_seconds=3600, meal_nudge=False,
                           devin_answers=False)
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    device = app.state.device
    fd = open_port()
    home = f"{mac_ip()}:8788"
    try:
        await asyncio.sleep(1.5)
        console(fd, f"backend {mac_ip()}:{PORT}")
        for _ in range(120):
            if device.has_boards():
                break
            await asyncio.sleep(0.5)
        else:
            raise SystemExit("The beaver did not connect to the review lab.")
        ws = next(iter(device._boards))
        console(fd, "still on")  # sliding lines at their start in the shots
        await asyncio.sleep(2)
        for name, frames, *rest in screens(time.time()):
            if frames:
                await device._send(ws, frames)
            for x, y in (rest[0] if rest else []):
                await asyncio.sleep(1.4)  # past the beaver's guard against touches on a card that just appeared
                console(fd, f"tap {x} {y}")
            if name is None:
                await asyncio.sleep(1.0)
                continue
            if name == "17-devindash-cart":  # Order unlocks once the cart was heard: a short silent reading
                await asyncio.sleep(0.5)
                sid = 1_000_000_777  # DevinDash's ids: the beaver takes the cart's reading only from it (source relay)
                await device._send(ws, [{"type": "speak", "id": sid, "text": CART["caption"], "audio_url": None, "stream": True,
                                         "source": "relay", "alert": True},
                                        *[sid.to_bytes(4, "little") + bytes(3200) for _ in range(5)],
                                        {"type": "speak_end", "id": sid}])
                await asyncio.sleep(1.2)
            # Past the new-card guard: its buttons are dim for 1.2 s after the card shows. The undo still takes the shot
            # 1 s after its tap, while its 3 s countdown runs.
            await asyncio.sleep(1.0 if name == "03c-yes-undo" else 2.8)
            capture(fd).save(OUT / f"{name}.png", optimize=True)
            print(OUT / f"{name}.png", flush=True)
        await device._send(ws, [CLOSE, board(time.time())])
    finally:
        console(fd, "still off")
        console(fd, f"backend {home}")  # back to the lab the hooks talk to
        await asyncio.sleep(1)
        os.close(fd)
        server.should_exit = True
        await serving


if __name__ == "__main__":
    asyncio.run(main())
