"""Scenario check for the lab firmware's screen (the "board"): Claude Code and Codex at the same time.

    ./run.sh e2e-board      prints one PASS/FAIL line per check and saves the mirrored screen under e2e/shots/board-*

A lab of its own (random port, no voice, temporary files) and a stand-in beaver that asks for the board, like the
lab firmware. Each step checks what the beaver would draw and screenshots the Watcher page's mirror of it.
Nothing here touches the live lab, the real Codex files or the physical beaver.
"""
import os as _os
_os.environ["BEAVER_NO_DESKTOP"] = "1"  # never the real clipboard, windows or keyboard
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(LAB / "backend"), str(LAB / "e2e")]
import uvicorn  # noqa: E402
import websockets  # noqa: E402
from emulator_check import SECRET, SHOTS, check, free_port, results  # noqa: E402
from playwright.async_api import async_playwright  # noqa: E402
from watch_serve import create_watch_app  # noqa: E402

CARD = 3.0
TMP = Path(tempfile.mkdtemp(prefix="beaver-board-"))
NOW = time.time()


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def setup_files() -> dict:
    """A usage monitor reading, a Claude transcript with a tab title, and an empty Codex sessions folder."""
    usage = TMP / "claude-status.json"
    usage.write_text(json.dumps({
        "updatedAt": iso(NOW),
        "fiveHour": {"usedPercent": 37, "resetsAt": NOW + 3600},
        "sevenDay": {"usedPercent": 56, "resetsAt": NOW + 32.7 * 3600},      # 80% of the week gone: on pace
        "fableWeekly": {"usedPercent": 79, "resetsAt": NOW + 32.7 * 3600},
    }))
    projects = TMP / "projects" / "p"
    projects.mkdir(parents=True)
    transcript = projects / "c1.jsonl"
    transcript.write_text(json.dumps({"type": "ai-title", "aiTitle": "Busy Beaver firmware review and notes"}) + "\n")
    day = time.localtime(NOW)
    codex_dir = TMP / "sessions" / f"{day.tm_year:04d}" / f"{day.tm_mon:02d}" / f"{day.tm_mday:02d}"
    codex_dir.mkdir(parents=True)
    return {"usage": usage, "transcripts": TMP / "projects", "transcript": transcript,
            "codex_root": TMP / "sessions", "rollout": codex_dir / "rollout-t-codex.jsonl", "state": TMP / "sessions.json"}


def codex_write(path: Path, *events: dict) -> None:
    with open(path, "a") as f:
        for payload in events:
            kind = "session_meta" if payload.get("type") == "session_meta" else "event_msg"
            body = {k: v for k, v in payload.items() if k != "type"} if kind == "session_meta" else payload
            f.write(json.dumps({"timestamp": iso(time.time()), "type": kind, "payload": body}) + "\n")


class FakeCodexLimits:
    """Stands in for the live `codex app-server` reading: nothing until Codex has been used in this scenario."""
    windows = None

    def view(self):
        return self.windows


LIMITS = FakeCodexLimits()


class Lab:
    def __init__(self, files: dict):
        self.port = free_port()
        self.app = create_watch_app(
            SECRET, speaker=None, card_seconds=CARD, usage_file=files["usage"], transcripts=files["transcripts"],
            codex_index=None, codex_sessions=files["codex_root"], state_file=files["state"], codex_limits=LIMITS)
        self._server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning"))

    async def __aenter__(self):
        self._task = asyncio.create_task(self._server.serve())
        while not self._server.started:
            await asyncio.sleep(0.05)
        return self

    async def __aexit__(self, *_):
        self._server.should_exit = True
        await self._task


class BoardBeaver:
    """Speaks the lab firmware's side of the protocol: hello with "board": true, then keeps every board it gets."""

    def __init__(self, port: int):
        self.port, self.boards, self._task = port, [], None

    async def __aenter__(self):
        self._ws = await websockets.connect(f"ws://127.0.0.1:{self.port}/ws?token={SECRET}")
        await self._ws.send(json.dumps({"type": "hello", "stream": True, "board": True}))
        self._task = asyncio.create_task(self._read())
        return self

    async def _read(self):
        async for raw in self._ws:
            if isinstance(raw, str):
                msg = json.loads(raw)
                if msg.get("type") == "board":
                    self.boards.append(msg)

    async def __aexit__(self, *_):
        self._task.cancel()
        await self._ws.close()

    async def until(self, test, timeout=8.0) -> dict | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.boards and test(self.boards[-1]):
                return self.boards[-1]
            await asyncio.sleep(0.1)
        return None


def rows(board: dict | None) -> list[tuple[str, str]]:
    return [(r["tag"], r["state"]) for r in (board or {}).get("rows", [])]


async def claude(page, base, event, **extra):
    payload = {"session_id": "c1", "cwd": "/Users/me/code/webapp", "hook_event_name": event, **extra}
    await page.request.post(f"{base}/hook/claude", data=json.dumps(payload), headers={"X-Beaver-Token": SECRET})


async def shot(page, name):
    await page.wait_for_timeout(400)
    await page.locator("#screen").screenshot(path=str(SHOTS / f"board-{name}.png"))


async def main() -> int:
    SHOTS.mkdir(parents=True, exist_ok=True)
    files = setup_files()
    extra = {"transcript_path": str(files["transcript"])}
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await (await browser.new_context(viewport={"width": 560, "height": 900}, device_scale_factor=2)).new_page()

        async with Lab(files) as lab, BoardBeaver(lab.port) as beaver:
            base = f"http://127.0.0.1:{lab.port}"
            await page.goto(f"{base}/?token={SECRET}")

            first = await beaver.until(lambda b: True)
            check("Board", "a beaver that asks for the board gets one right after hello", first is not None)
            claude_bar = (first or {}).get("usage", [])
            check("Usage", "the usage bar has the Claude logo group with 5h, week and Fable",
                  [i["label"] for g in claude_bar for i in g["items"]] == ["5h", "wk", "Fable"], str(claude_bar))
            check("Usage", "colors follow the monitor: 5h 37% normal, week 56% and Fable 79% on pace (green)",
                  [i["tone"] for g in claude_bar for i in g["items"]] == ["normal", "good", "good"], str(claude_bar))

            await claude(page, base, "UserPromptSubmit", **extra)
            b = await beaver.until(lambda b: rows(b) == [("WEBAPP", "working")])
            check("Claude", "a Claude Code prompt shows one row, WEBAPP working", b is not None, str(rows(beaver.boards[-1])))
            await shot(page, "1-claude-working")

            codex_write(files["rollout"], {"type": "session_meta", "id": "t-codex", "cwd": "/Users/me/code/api"},
                        {"type": "user_message", "message": "Add retries to the payment client"},
                        {"type": "task_started"})
            b = await beaver.until(lambda b: ("API", "working") in rows(b))
            check("Codex", "a Codex turn that starts shows as working (from Codex's own files, no notify needed)",
                  b is not None, str(rows(beaver.boards[-1])))
            check("Codex", "two sessions at once: both rows, headline '2 working'",
                  b is not None and len(rows(b)) == 2 and b["headline"] == "2 working", str(b and (b["headline"], rows(b))))
            check("Rows", "each row has a short title, and the mirror draws two spinners beside the beaver, no headline",
                  b is not None and all(r.get("title") for r in b["rows"])
                  and await page.locator("#rows-top .icon-working").count() == 2
                  and all(r.get("where") for r in b["rows"])
                  and await page.locator("#caption").is_hidden(), str(b and b["rows"]))
            await shot(page, "2-claude-and-codex-working")

            LIMITS.windows = [{"label": "5h", "used": 40.0, "resets_at": NOW + 7200},
                              {"label": "wk", "used": 30.0, "resets_at": NOW + 3 * 86400}]  # the account, read live
            codex_write(files["rollout"], {"type": "task_complete", "last_agent_message": "Done: retries with backoff."})
            await page.request.post(f"{base}/hook/codex", data=json.dumps(
                {"type": "agent-turn-complete", "thread-id": "t-codex", "cwd": "/Users/me/code/api"}),
                headers={"X-Beaver-Token": SECRET})
            b = await beaver.until(lambda b: (b.get("card") or {}).get("agent") == "Codex")
            check("Codex", "a finished Codex turn shows the card: Codex, its title, finished",
                  b is not None and b["card"]["title"].startswith("Add retries") and b["card"]["status"] == "finished",
                  str(b and b["card"]))
            bar = (b or {}).get("usage", [])
            check("Usage", "with Codex recently used, the bar has the Claude and Codex logos",
                  [g["logo"] for g in bar] == ["claude", "codex"], str([g["logo"] for g in bar]))
            check("Usage", "two agents on one line: short labels 5h, w, F and Codex 5h 40%, w 30%",
                  [(i["label"], i["pct"]) for g in bar for i in g["items"]] ==
                  [("5h", 37), ("w", 56), ("F", 79), ("5h", 40), ("w", 30)], str(bar))
            await shot(page, "3-codex-finished-card")

            b = await beaver.until(lambda b: not b.get("card") and ("API", "finished") in rows(b), timeout=CARD + 4)
            check("Card", "the card goes away: WEBAPP working and API done stay as rows",
                  b is not None and set(rows(b)) == {("WEBAPP", "working"), ("API", "finished")}, str(rows(beaver.boards[-1])))
            await shot(page, "4-rows-after-card")

            await page.click("#focus")
            b = await beaver.until(lambda b: b.get("focus") is True)
            check("Focus", "the page's Focus button turns focus mode on and the beaver gets the FOCUS tag", b is not None)
            check("Focus", "the mirror shows the FOCUS tag and the button says it is on",
                  await page.locator("#focus-badge").is_visible() and (await page.inner_text("#focus")) == "Focus: on")

            await claude(page, base, "Notification", message="Claude needs your permission to use Bash", **extra)
            b = await beaver.until(lambda b: ("WEBAPP", "waiting") in rows(b))
            check("Claude", "a permission prompt turns the Claude row to needs you", b is not None, str(rows(beaver.boards[-1])))
            await shot(page, "5-claude-needs-you-in-focus")

        async with Lab(files) as lab, BoardBeaver(lab.port) as beaver:
            base = f"http://127.0.0.1:{lab.port}"
            await page.goto(f"{base}/?token={SECRET}")
            b = await beaver.until(lambda b: ("WEBAPP", "waiting") in rows(b))
            check("Restart", "after a lab restart the Claude session is still there, still waiting, focus still on",
                  b is not None and b.get("focus") is True,
                  str(rows(beaver.boards[-1]) if beaver.boards else None))
            b = await beaver.until(lambda b: ("API", "finished") in rows(b))
            check("Restart", "and the Codex session comes back from its files, without a word", b is not None,
                  str(rows(beaver.boards[-1]) if beaver.boards else None))
            await shot(page, "6-after-restart")
        await browser.close()

    failed = [r for r in results if not r[2]]
    for idea, name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  [{idea}] {name}" + ("" if ok else f"\n      {detail}"))
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed. Screens: {SHOTS}/board-*.png")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
