"""Every mood of the beaver in under a minute, on the real beaver, with example sessions (Dec 15).

    ./run.sh mood-demo [shots_dir]

The beaver must be on USB and on the same Wi-Fi. Like review_screens.py, the lab on 8788 keeps running for the hooks:
this serves a second lab on 8790 with no sources, points the beaver at it over USB, plays the sessions below on a fast
clock (hungry after 4 s, a 20 s prompt cache), then points the beaver back at 8788. With a shots_dir it also saves a
PNG of each mood. The sessions are examples and nothing reaches an agent. Nothing is spoken: the walk is for the
screen, and every change is shown without its announcement.

  0 s  resting   nothing running
  3 s  busy      two agents working
  7 s  perked    Claude Code asks a question
 11 s  hungry    it has waited (4 s here, 20 minutes for real)
 17 s  panic     its cache is in its last 10 s (the orange countdown and the beep)
 27 s  fainted   the cache ran out: three logs off the dam
 31 s  fed       answered at the Mac: a chomp, no log (the cache was cold)
 33 s  perked    Codex asks; 36 s answered from its row: a chomp and a log
 39 s  resting   all done
 41 s  asleep    quiet hours; Devin asks in the night, silently
 47 s  perked    morning: straight to perked, never fainted
 50 s  fed       a chomp and a log; 53 s all done

Then lunch, after the moods: the Lunch row opens DevinDash's own flow on a replay of example past orders (no Devin, no
DoorDash), the beaver fetches while the cart is rebuilt, Order runs its 3 s undo into a dry run ("Nothing ordered"),
and the beaver shows the takeout bag it would hold after a real order. Nothing is ever ordered: the replay's DevinDash
runs with DRY_RUN=true, and this script never sets DEVINDASH_REAL_ORDERS.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

os.environ["BEAVER_HUNGRY_MINUTES"] = str(4 / 60)  # before the lab reads them: the fast clock
os.environ["BEAVER_CACHE_MINUTES"] = str(20 / 60)
os.environ["DEVINDASH_FIXTURE"] = "e2e/data/devindash_replay_reorder.json"  # "Reorder my usual lunch", 3 past orders
os.environ.pop("DEVINDASH_REAL_ORDERS", None)

import uvicorn  # noqa: E402

LAB = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB / "scripts"))
from review_screens import console, mac_ip  # noqa: E402
from screen_shot import capture, open_port  # noqa: E402

from beaver_mood import BeaverMood  # noqa: E402
from watch_serve import SaySpeaker, create_watch_app, ensure_secret, start_devindash  # noqa: E402

PORT = 8790
LUNCH_ROW = (160, 202)  # the big face's Lunch row
ORDER = (236, 188)  # the cart's Order button
DELIVERY = (235, 38)  # "Pickup or delivery?": Delivery
ARGS = [a for a in sys.argv[1:] if a != "--lunch"]
OUT = Path(ARGS[0]) if ARGS else None
LUNCH_ONLY = "--lunch" in sys.argv  # only the lunch part (to film it again)
NIGHT = {"on": False}


def drain(fd: int) -> bytes:
    """What the beaver printed on USB since the last look, so a failed connection shows why."""
    import select
    out = b""
    while select.select([fd], [], [], 0)[0]:
        out += os.read(fd, 4096)
    return b"".join(line + b"\n" for line in out.splitlines() if b"frame avg" not in line and b"loops" not in line)


QUIET = (23 * 60, 23 * 60 + 1)  # the demo's quiet hours: one minute at 11 PM, which the night segment pretends it is


def demo_local(now: float) -> time.struct_time:
    """The real clock (the bag's arrival window reads it), except 11 PM during the night segment."""
    return time.struct_time((2026, 12, 15, 23, 0, 0, 1, 349, 0)) if NIGHT["on"] else time.localtime(now)


CLAUDE = dict(source="claude", sid="demo-auth", name="Refactor the auth flow", repo="api")
CODEX = dict(source="codex", sid="demo-flaky", name="Fix the flaky checkout test", repo="web")
DEVIN = dict(source="devin", sid="demo-billing", name="Migrate billing to Stripe", repo="billing")


async def play(app, fd: int | None) -> None:
    watcher, start = app.state.watcher, time.monotonic()

    async def at(second: float) -> None:
        await asyncio.sleep(max(0.0, start + second - time.monotonic()))

    async def set_state(session: dict, state: str, detail: str = "") -> None:
        sid = session["sid"]
        await watcher.update(session["source"], sid, name=session["name"], state=state, detail=detail,
                             repo=session["repo"], quiet=True)

    async def shot(name: str) -> None:
        await watcher.publish()
        view = app.state.beaver.view(watcher.snapshot(include_hidden=True)["sessions"])
        print(f"{time.monotonic() - start:4.0f} s  {name:16} {view['mood']:8} dam {view['dam']}  chomps {view['chomp']}", flush=True)
        if OUT is not None and fd is not None:
            await asyncio.sleep(1.2)  # the frame lands and the animation settles
            image = await asyncio.to_thread(capture, fd)
            image.save(OUT / f"{name}.png", optimize=True)
            print(OUT / f"{name}.png", flush=True)

    if LUNCH_ONLY:
        await lunch(app, fd, shot)
        return
    await shot("01-resting")
    await at(3)
    await set_state(CLAUDE, "working")
    await set_state(CODEX, "working")
    await shot("02-busy")
    await at(7)
    await set_state(CLAUDE, "waiting", "Should I also update the docs?")
    await shot("03-perked")
    await at(11.5)
    await shot("04-hungry")
    await at(17.5)
    await shot("05-panic")
    await at(28)
    await shot("06-fainted")
    await at(31)
    await set_state(CLAUDE, "working")  # answered at the Mac
    await shot("07-chomp")
    await at(33)
    await set_state(CODEX, "waiting", "Run the whole suite again?")
    await watcher.publish()
    await at(36)
    await set_state(CODEX, "working")  # answered from its row
    await watcher.publish()
    await at(39)
    await set_state(CLAUDE, "finished")
    await set_state(CODEX, "finished")
    await watcher.publish()
    await at(41)
    NIGHT["on"] = True
    await shot("08-asleep")
    await at(43)
    await set_state(DEVIN, "waiting", "Should I open the pull request?")
    await watcher.publish()
    await at(47)
    NIGHT["on"] = False
    await shot("09-awake-perked")
    await at(50)
    await set_state(DEVIN, "working")
    await watcher.publish()
    await at(53)
    await set_state(DEVIN, "finished")
    await shot("10-dam")
    mood = app.state.beaver
    print(f"Moods done in {time.monotonic() - start:.0f} s: {mood.chomp} chomps, {mood.dam} logs on the dam.", flush=True)
    if fd is not None:
        await lunch(app, fd, shot)


async def lunch(app, fd: int, shot) -> None:
    device, mood = app.state.device, app.state.beaver

    async def until(check, seconds: float, what: str) -> bool:
        for _ in range(int(seconds * 4)):
            if check():
                return True
            await asyncio.sleep(0.25)
        print(f"lunch: no {what} after {seconds:.0f} s", flush=True)
        return False

    def dash_mood() -> str:
        return next(iter(device._dash_mood.values()), ("", ""))[0] if device._dash_mood else ""

    def food_card() -> bool:
        return any(food.shown for food in device._food.values())

    await asyncio.sleep(2)
    console(fd, f"tap {LUNCH_ROW[0]} {LUNCH_ROW[1]}")
    if not await until(food_card, 60, "past orders card"):
        return
    await asyncio.sleep(1.5)  # past the new card's guard
    await shot("11-lunch-orders")
    console(fd, "tap 160 70")  # the first past order
    await asyncio.sleep(2.0)  # it asks pickup or delivery
    console(fd, f"tap {DELIVERY[0]} {DELIVERY[1]}")
    if await until(lambda: dash_mood() == "thinking", 30, "working screen"):
        await asyncio.sleep(1.5)
        await shot("12-fetching")
    if not await until(lambda: dash_mood() == "confirm", 90, "cart"):
        return
    await asyncio.sleep(14)  # Order arms only once the beaver has read the cart out to the end (about 10 s)
    await shot("13-cart")
    console(fd, f"tap {ORDER[0]} {ORDER[1]}")
    if not await until(lambda: dash_mood() == "ordered", 15, "dry-run result"):  # the 3 s undo ran out: a dry run
        return
    await asyncio.sleep(1.0)
    await shot("14-nothing-ordered")
    if not await until(lambda: not device._dash, 60, "return to the board"):
        return
    mood.hold_bag("30-40 min")  # what a real order would leave: the demo never places one
    await asyncio.sleep(1)
    await shot("15-takeout-bag")


async def main() -> None:
    if OUT is not None:
        OUT.mkdir(parents=True, exist_ok=True)
    secret = ensure_secret(LAB / "backend" / ".env")
    beaver = BeaverMood(quiet=QUIET, local_time=demo_local)
    beaver.dam = 3  # a few logs already, so the faint has something to knock off
    os.environ["BEAVER_RUN_DIR"] = str(LAB / "run" / "mood-demo")  # its own DevinDash, never the running lab's
    (LAB / "run" / "mood-demo").mkdir(parents=True, exist_ok=True)
    dash = start_devindash("replay", secret)
    app = create_watch_app(secret, usage_file=None, transcripts=None, codex_index=None, codex_sessions=None,
                           state_file=None, devindash_url=dash, v1=True, meal_nudge=False, devin_answers=False,
                           beaver=beaver, speaker=SaySpeaker())
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    device = app.state.device
    fd = open_port()
    home = f"{mac_ip()}:8788"
    try:
        await asyncio.sleep(1.5)
        console(fd, f"backend {mac_ip()}:{PORT}")
        said = b""
        for _ in range(180):  # a Wi-Fi rejoin can walk every saved network first, about 10 s each
            if device.has_boards():
                break
            await asyncio.sleep(0.5)
            said = (said + await asyncio.to_thread(drain, fd))[-2000:]
        else:
            print(said.decode("utf-8", "replace"))
            raise SystemExit("The beaver did not connect to the demo lab (its last lines above).")
        await asyncio.sleep(2)  # past the beaver's first board, which only records the chomp count
        await play(app, fd)
        await asyncio.sleep(3)
    finally:
        console(fd, f"backend {home}")  # back to the lab the hooks talk to
        await asyncio.sleep(1)
        os.close(fd)
        server.should_exit = True
        await serving


if __name__ == "__main__":
    asyncio.run(main())
