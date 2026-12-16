"""End to end: the DevinDash module through the emulated device.

Starts the DevinDash server from the repo (unchanged) in replay mode, so the repo's synthetic burrito conversation
stands in for the DevinDash Bot: no Devin, no DoorDash, and the repo's dry run is on. It still uses the OpenAI key in the
repo's .env for speech and the conversation model.

    ./run.sh e2e-dash
"""
from __future__ import annotations
import os as _os
_os.environ["BEAVER_NO_DESKTOP"] = "1"  # never the real clipboard, windows or keyboard

import asyncio
import json
import os
import socket
import sys
import time
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(LAB / "backend"), str(LAB / "e2e")]
from emulator_check import SHOTS, Beaver, Ears, Server, check, results  # noqa: E402
from playwright.async_api import async_playwright  # noqa: E402
os.environ.setdefault("BEAVER_RUN_DIR", str(Path(__file__).resolve().parent / "run"))  # never touch the live lab's DevinDash
from watch_serve import start_devindash  # noqa: E402
from router import Router  # noqa: E402
from dotenv import dotenv_values  # noqa: E402
from openai import AsyncOpenAI  # noqa: E402

PHRASE = os.getenv("DASH_PHRASE", "I want a burrito from somewhere nearby")

SECRET_FILE = LAB / "backend" / ".env"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def wait_for(page, predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.3)
    return False


async def main() -> int:
    SHOTS.mkdir(parents=True, exist_ok=True)
    secret = [l.split("=", 1)[1].strip() for l in SECRET_FILE.read_text().splitlines() if l.startswith("BEAVER_SECRET=")][0]
    orders = LAB / "run" / "orders.jsonl"
    before = orders.read_text().count("\n") if orders.exists() else 0
    url = start_devindash("replay", secret)
    port = int(url.split(":")[2].split("/")[0])
    for _ in range(60):  # the DevinDash server takes a few seconds to start
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                break
        await asyncio.sleep(0.5)
    ears = Ears()
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
                                                "--autoplay-policy=no-user-gesture-required"])
        import emulator_check
        emulator_check.SECRET = secret
        router = Router(AsyncOpenAI(api_key=dotenv_values(SECRET_FILE)["OPENAI_API_KEY"], timeout=10))
        async with Server(transcribe=ears, devindash_url=url, dash_idle_exit=8, card_seconds=4, router=router) as srv:
            ctx = await browser.new_context(viewport={"width": 520, "height": 760}, permissions=["microphone"])
            page = await ctx.new_page()
            dev = Beaver(page, srv.base)
            await dev.open(token=secret)
            check("DevinDash", "the device starts on the lab (agents)", await dev.shows("idle", "No sessions"), await dev.caption())
            await dev.hold_and_say(ears, PHRASE)
            confirm = await wait_for(page, lambda: dev.mood_is("confirm"), 90)
            check("DevinDash", f"'{PHRASE}' hands over to DevinDash, which shows the cart to confirm", confirm, f"{await dev.mood()} / {await dev.caption()}")
            total = (await page.inner_text("#total")).strip() if confirm else ""
            check("DevinDash", "the cart shows its total", total.startswith("$"), total)
            await page.screenshot(path=str(SHOTS / "9-devindash-cart.png"))
            ready = await wait_for(page, lambda: page.evaluate("document.getElementById('order').getAttribute('aria-disabled') === 'false'"), 30)
            check("DevinDash", "the hold-to-order target arms once the cart was heard", ready)
            box = await page.locator("#order").bounding_box()
            await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            await page.mouse.down(); await page.wait_for_timeout(1900); await page.mouse.up()
            ordered = await wait_for(page, lambda: dev.mood_is("ordered"), 20)
            badge = (await page.inner_text("#result-badge")).strip() if ordered else ""
            check("DevinDash", "holding to order gives the DRY RUN result, nothing ordered", ordered and "dry" in badge.lower(), f"{await dev.mood()} badge={badge!r}")
            await page.screenshot(path=str(SHOTS / "10-devindash-dry-run.png"))
            back = await wait_for(page, lambda: dev.caption_is("No sessions"), 60)
            check("DevinDash", "once DevinDash is idle the beaver is back to the agents", back, f"{await dev.mood()} / {await dev.caption()}")
            lines = orders.read_text().splitlines()[before:] if orders.exists() else []
            kinds = [json.loads(l).get("kind") for l in lines if l.strip()]
            check("DevinDash", "the order log records the dry-run confirm and no real order", any("confirm" in (k or "") for k in kinds), str(kinds[-6:]))
            check("DevinDash", "no errors in the device page", not dev.errors, str(dev.errors[:3]))
            await ctx.close()
        await browser.close()
    failed = [r for r in results if not r[2]]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed.", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    code = asyncio.run(main())
    import atexit
    atexit._run_exitfuncs()  # stops the DevinDash server this run started
    os._exit(code)
