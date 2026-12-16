"""End-to-end check of voice tasks through the emulated device, with fake coding-agent CLIs.

    ./run.sh e2e-tasks      prints one PASS/FAIL line per check and saves screenshots under e2e/shots/tasks-*

A lab of its own on a random port (voice tasks, easy yes and approvals on, real speech from `say`, scripted ears and a
clock the test can move), one throwaway git repo as the only target, and fake `claude` and `codex` first on the PATH
that replay sanitized fixtures (backend/tests/fakes). The repo's browser beaver at /device draws the lab's task card and
is driven the way a person drives it: hold to talk, then hold the bar. The lab firmware starts a task only from its New
task screen (Dec 5: holding its main screen never listens): a stand-in lab beaver speaks that side of the protocol
(the board's agents, "task_agent" before the hold, then Start, Cancel or Redo on the card); the touch code itself
needs the real beaver.
Nothing here starts a real agent, calls a model or Devin, or touches the live lab, the physical beaver or your repos.
"""
from __future__ import annotations
import os as _os
_os.environ["BEAVER_NO_DESKTOP"] = "1"  # never the real clipboard, windows or keyboard

import asyncio
import hashlib
import inspect
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import websockets
from playwright.async_api import async_playwright

LAB = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(LAB / "e2e")]
from emulator_check import SECRET, SHOTS, Beaver, Clock, Ears, Server, check, results  # noqa: E402
from targets import Target  # noqa: E402
from task_manager import Pinned, TaskSettings  # noqa: E402
from task_parser import parse_task, readback  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="beaver-tasks-"))
REPO = TMP / "scratch"
FAKES = LAB / "backend" / "tests" / "fakes"
FAKE_ENV = TMP / "fake.env"
CLAUDE_LOG = TMP / "claude.log"
TARGETS = [Target("scratch", REPO, "", ("scratch", "scratch repo"), True, None, False)]
ASK = "New task: Claude, investigate scratch, why the footer test fails on Mondays"
FIX = "New task: Claude, fix in scratch, the footer date that breaks on Mondays"
OTHERS = ["New task: Claude, check scratch, what the footer prints on Sundays",
          "New task: Claude, look into scratch, how the footer reads the clock",
          "New task: Claude, investigate scratch, which footer test is flaky today"]


class FakeModel:
    """Stands in for gpt-4.1-mini: it hears no fields in a task line (the fixed rules read it), and every question is
    easy, so only the deny list can keep a question off the card."""

    def __init__(self):
        self.chat = self.completions = self

    async def create(self, **kwargs):
        if kwargs["response_format"]["json_schema"]["name"] == "task":
            answer = {"agent": "", "mode": "", "repo": "", "task": "", "title": "", "unclear": False}
        else:
            answer = {"easy": True, "category": "run_tests", "confidence": 0.95}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(answer)))])


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True, text=True).stdout.strip()


def tree_print():
    """git status, the branch and a hash of every file outside .git: the user's tree, to compare before and after."""
    files = sorted(p for p in REPO.rglob("*") if p.is_file() and ".git" not in p.parts)
    return (git("status", "--porcelain"), git("branch", "--show-current"),
            {str(p.relative_to(REPO)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files})


def setup() -> TaskSettings:
    """The throwaway repo (one commit, then unfinished work of the user's own) and the fake CLIs on the PATH."""
    REPO.mkdir()
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.com")
    (REPO / "footer.py").write_text("print('footer')\n")
    git("add", "-A")
    git("commit", "-q", "-m", "first")
    (REPO / "footer.py").write_text("print('my own work in progress')\n")
    folder = TMP / "bin"
    folder.mkdir()
    for name in ("claude", "codex"):
        exe = folder / name
        exe.write_text(f"#!/bin/sh\n. {shlex.quote(str(FAKE_ENV))}\nexport FAKE_VARIANT FAKE_ANSWER FAKE_WRITE FAKE_PAUSE\n"
                       f"FAKE_LOG={shlex.quote(str(TMP / f'{name}.log'))} "
                       f"exec {shlex.quote(sys.executable)} -B {shlex.quote(str(FAKES / f'fake_{name}.py'))} \"$@\"\n")
        exe.chmod(0o755)
    os.environ["PATH"] = f"{folder}:{os.environ.get('PATH', '')}"
    fake(answer="")
    return TaskSettings(TMP / "run", TARGETS, "scratch", claude=Pinned.at(shutil.which("claude"), "fake"),
                        codex=Pinned.at(shutil.which("codex"), "fake"), model=FakeModel(), easy_yes=True,
                        worktree_root=TMP / "worktrees")


def fake(*, answer: str, write: str = "", pause: float = 0) -> None:
    """What the fake claude does on its next run."""
    values = {"FAKE_VARIANT": "ok", "FAKE_ANSWER": answer, "FAKE_WRITE": write, "FAKE_PAUSE": str(pause)}
    FAKE_ENV.write_text("".join(f"{key}={shlex.quote(value)}\n" for key, value in values.items()))


def runs() -> list[dict]:
    return [json.loads(line) for line in CLAUDE_LOG.read_text().splitlines()] if CLAUDE_LOG.exists() else []


async def until(test, timeout: float = 10.0) -> bool:
    """test() comes true (it may return a value or an awaitable) within the timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ok = test()
        if inspect.isawaitable(ok):
            ok = await ok
        if ok:
            return True
        await asyncio.sleep(0.1)
    return False


def task_number(speech: dict | None) -> int:
    """7 from the spoken 'Started. Task 7.', or 0."""
    return int(speech["text"].rsplit(" ", 1)[1].rstrip(".")) if speech else 0


async def hold_bar(page, seconds: float) -> None:
    """Press the card's bar for this long, like a finger on the beaver's screen."""
    box = await page.locator("#lab-hold").bounding_box()
    await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    await page.mouse.down()
    await page.wait_for_timeout(int(seconds * 1000))
    await page.mouse.up()


def holds(dev: Beaver, start: int) -> list[dict]:
    return [m for m in dev.sent[start:] if m.get("type") == "confirm_hold"]


class LabBeaver:
    """A lab-firmware beaver (hello with "board"), as far as the New task screen goes: it holds to talk, says which
    agent first when the hold began on one, touches the card's buttons, and reports every line it is sent as played."""

    def __init__(self, port: int):
        self.port, self.log, self.played, self.turn = port, [], [], 0

    async def __aenter__(self):
        self._ws = await websockets.connect(f"ws://127.0.0.1:{self.port}/ws?token={SECRET}")
        await self.send({"type": "hello", "stream": True, "board": True})
        self._task = asyncio.create_task(self._read())
        return self

    async def __aexit__(self, *_):
        self._task.cancel()
        await self._ws.close()

    async def _read(self):
        try:
            async for raw in self._ws:
                if isinstance(raw, str):
                    msg = json.loads(raw)
                    self.log.append(msg)
                    if msg.get("type") == "speak_end":  # the line was played to the end on this beaver
                        await self.send({"type": "speak_done", "id": msg["id"]})
                        self.played.append(msg["id"])
        except websockets.ConnectionClosed:
            pass

    async def send(self, msg: dict) -> None:
        await self._ws.send(json.dumps(msg))

    def last(self, kind: str) -> dict | None:
        return next((m for m in reversed(self.log) if m.get("type") == kind), None)

    @property
    def card(self) -> dict | None:
        """The decision card on its screen now."""
        card = self.last("choice")
        return card if card and card.get("id") else None

    async def hold(self, ears: Ears, words: str, agent: str | None = None) -> None:
        """Hold and speak; `agent`: the hold began on that agent of the New task screen."""
        self.turn += 1
        ears.lines.append(words)
        if agent:
            await self.send({"type": "task_agent", "agent": agent})
        await self.send({"type": "ptt_start", "turn": self.turn})
        await self._ws.send(b"\x01\x00" * 16000)
        await self.send({"type": "ptt_end", "turn": self.turn})

    async def choose(self, index: int) -> None:
        await self.send({"type": "choose", "id": self.card["id"], "index": index})


async def main() -> int:
    SHOTS.mkdir(parents=True, exist_ok=True)
    settings = setup()
    clock, ears = Clock(), Ears()
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=[
            "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream", "--autoplay-policy=no-user-gesture-required",
        ])
        async with Server(transcribe=ears, clock=clock, approvals=True, approval_seconds=4, card_seconds=3.0,
                          transcripts=TMP / "projects", tasks=settings) as srv:
            tasks = srv.app.state.tasks
            ctx = await browser.new_context(viewport={"width": 520, "height": 760}, permissions=["microphone"])
            page = await ctx.new_page()
            dev = Beaver(page, srv.base)
            await dev.open()
            async def card_shown() -> bool:
                return await page.locator("#lab-card").is_visible()

            async def card_hidden() -> bool:
                return await page.locator("#lab-card").is_hidden()

            async def armed() -> bool:
                return await page.get_attribute("#lab-hold", "aria-disabled") == "false"

            # 1. A task line draws the card and reads it back; the bar arms only once the readback was played.
            line = readback(await parse_task(ASK, TARGETS, "scratch"))
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, ASK)
            check("Card", "a task line draws the card on the beaver", await until(card_shown),
                  f"speaks={[s['text'] for s in dev.speaks[mark:]]}")
            check("Card", "the card shows the task, what the agent may do, and what was heard",
                  (await page.inner_text("#lab-card-title")) == "why the footer test fails on Mondays"
                  and (await page.inner_text("#lab-card-detail")) == "Claude in scratch: investigate, read only"
                  and (await page.inner_text("#lab-card-text")) == ASK,
                  await page.inner_text("#lab-card"))
            check("Card", "the bar is disabled while the readback plays", not await armed())
            sent = len(dev.sent)
            await hold_bar(page, 1.6)
            check("Card", "a hold before the readback was played does nothing", not holds(dev, sent) and not runs())
            heard = await dev.hears(line, start=mark, timeout=20)
            check("Card", "the readback is spoken: agent, repo, mode, safety, task", heard is not None,
                  f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Card", "after speak_done the bar arms", await until(armed), str(dev.played[-3:]))
            await dev.shot("tasks-1-card")

            sent = len(dev.sent)
            await hold_bar(page, 1.0)
            await asyncio.sleep(0.5)
            check("Hold", "a 1.0 s hold does nothing", not holds(dev, sent) and tasks.card is not None and not runs())
            card_id = tasks.card.id
            mark = len(dev.speaks)
            async with websockets.connect(f"ws://127.0.0.1:{srv.port}/ws?token={SECRET}") as other:
                await other.send(json.dumps({"type": "confirm_hold", "id": "start-99-1"}))
                stale = await dev.hears("That card is gone. Nothing started.", start=mark)
                await other.send(json.dumps({"type": "confirm_hold", "id": card_id}))
                unheard = await dev.hears("Wait for the beaver to finish reading. Nothing started.", start=mark)
            check("Hold", "a stale card id is refused", stale is not None and tasks.card is not None and not runs())
            check("Hold", "the right id from a beaver that never played the readback is refused",
                  unheard is not None and tasks.card is not None and not runs())

            # The Watcher page: typed text never accepts, and Start works only from this Mac.
            watch = await ctx.new_page()
            await watch.goto(f"{srv.base}/?token={SECRET}")
            check("Page", "the Watcher page shows the card with Start and Cancel",
                  await until(lambda: watch.locator("#task-card").is_visible())
                  and (await watch.inner_text("#task-start")) == "Hold to start")
            mark = len(dev.speaks)
            await watch.fill("#words", "yes")
            await watch.press("#words", "Enter")
            typed = await dev.hears("Hold the bar to start.", start=mark)
            check("Page", "typed yes says 'Hold the bar to start.' and starts nothing",
                  typed is not None and tasks.card is not None and not runs())
            async with websockets.connect(f"ws://127.0.0.1:{srv.port}/watch/ws?token={SECRET}",
                                          additional_headers={"X-Forwarded-For": "192.0.2.10"}) as far:
                await far.recv()
                await far.send(json.dumps({"type": "task_card", "action": "start", "id": card_id}))
                await asyncio.sleep(1.0)
            check("Page", "Start from a page reached over the network starts nothing",
                  tasks.card is not None and tasks.card.id == card_id and not runs())

            # 2. A 1.5 s hold starts the task; the row shows the step line; the end speaks the first line.
            fake(answer="The footer test reads the clock in local time. It fails when Monday starts in UTC first.\n\n"
                        "The fix is one line in footer.py.", pause=4)
            mark, sent = len(dev.speaks), len(dev.sent)
            await hold_bar(page, 1.7)
            started = await dev.hears("Started. Task 1.", start=mark)
            check("Hold", "a 1.5 s hold sends confirm_hold with the card's id and starts the task",
                  [m.get("id") for m in holds(dev, sent)] == [card_id] and started is not None,
                  f"{holds(dev, sent)} {[s['text'] for s in dev.speaks[mark:]]}")
            check("Hold", "the card leaves the beaver", await until(card_hidden))
            check("Run", "the fake claude ran in the repo, read only, with the lab's own session id",
                  await until(runs)
                  and os.path.realpath(runs()[0]["cwd"]) == os.path.realpath(REPO)
                  and "--session-id" in runs()[0]["argv"] and "Read,Grep,Glob" in runs()[0]["argv"], str(runs()[:1]))
            step = await until(lambda: watch.locator("#detail", has_text="reading builder.py").is_visible())
            check("Run", "a running row shows the step line", step and srv.app.state.watcher.state_of("claude", "task-1")
                  == "working", await watch.inner_text("#detail"))
            await watch.screenshot(path=str(SHOTS / "tasks-2-running-watcher.png"), full_page=True)
            done = await dev.hears("Claude finished task 1 on scratch: The footer test reads the clock in local time. "
                                   "It fails when Monday starts in UTC first. Details on your Mac.", start=mark, timeout=20)
            check("Run", "the end speaks the answer's first line", done is not None,
                  f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Run", "the Tasks panel shows the result and how to pick the session up",
                  await until(lambda: watch.locator("#task-list", has_text="--fork-session").is_visible()),
                  await watch.inner_text("#task-list"))

            # 3. No hold: the card expires and the CLI is never called.
            before = len(runs())
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, OTHERS[0])
            await dev.hears(readback(await parse_task(OTHERS[0], TARGETS, "scratch")), start=mark, timeout=20)
            clock.offset += 31
            await tasks.tick()
            expired = await dev.hears("Expired. Nothing started.", start=mark)
            check("Expire", "no hold for 30 s: 'Expired. Nothing started.'", expired is not None and await until(card_hidden))
            check("Expire", "the fake CLI was never called for it", len(runs()) == before)

            # 4. Cancel: 'Dropped.'
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, OTHERS[1])
            await until(card_shown)
            await page.click("#lab-cancel")
            dropped = await dev.hears("Dropped.", start=mark, timeout=20)
            check("Cancel", "Cancel on the beaver: 'Dropped.'", dropped is not None and len(runs()) == before)

            # 4b. The New task screen on a lab beaver: the board offers the agents, a hold on one is a task for it (no
            # "new task" said), the card names agent and repo and reads back without the hold, Redo replaces it for the
            # same agent, Cancel drops it, and Start (once the readback was played there) starts it.
            async with LabBeaver(srv.port) as lab:
                board = await until(lambda: lab.last("board"))
                check("New task", "the board offers the agents whose CLI was found (no Devin client here)",
                      board and lab.last("board").get("tasks") == ["claude", "codex"], str((lab.last("board") or {}).get("tasks")))
                words = "Investigate why the footer test fails on Mondays"
                await lab.hold(ears, words, agent="codex")
                await until(lambda: lab.card and lab.card["id"].startswith("task:start-"))
                first = lab.card or {}
                want = readback(await parse_task(words, TARGETS, "scratch", agent="codex")).removesuffix(" Hold to start.")
                check("New task", "the words alone become Codex's card: agent, 'New task - scratch', the readback, "
                      "Start, Cancel and Redo",
                      first.get("agent") == "Codex" and first.get("title") == "New task - scratch"
                      and first.get("question") == want and first.get("options") == ["Start", "Cancel"]
                      and first.get("other") is True and first.get("other_label") == "Redo", str(first))
                await lab.hold(ears, "Claude, report, which footer test is flaky today")  # Redo: no agent sent
                await until(lambda: lab.card and lab.card["id"] != first.get("id"))
                redo = lab.card or {}
                check("New task", "Redo replaces the card for the same agent, whatever name was said",
                      redo.get("agent") == "Codex" and redo.get("question", "").startswith("Codex in scratch. Report, read only:")
                      and getattr(tasks._store.get(int(first.get("id", "task:x-0").split("-")[1])), "state", "") == "stopped",
                      str(redo))
                mark = len(dev.speaks)
                await lab.choose(1)
                dropped = await dev.hears("Dropped.", start=mark, timeout=20)
                check("New task", "Cancel drops it at once and the card leaves the beaver",
                      dropped is not None and tasks.card is None and await until(lambda: lab.card is None))
                before = len(runs())
                fake(answer="The footer reads the clock in local time.")
                mark = len(dev.speaks)
                await lab.hold(ears, words, agent="claude")
                await until(lambda: tasks.card is not None and tasks.card.speak_id in lab.played, 20)
                await lab.choose(0)
                await until(lambda: len(runs()) > before, 20)
                task = tasks._store.all()[-1]
                check("New task", "Start after the readback starts Claude Code on the words alone",
                      len(runs()) > before and (task.agent, task.transcript) == ("claude", words)
                      and runs()[-1]["argv"][-1].endswith(words),
                      f"{task.agent} {task.state} {[r['argv'][-1][-60:] for r in runs()[before:]]} "
                      f"{[s['text'] for s in dev.speaks[mark:]]}")
                await until(lambda: task.state == "finished", 20)  # done before the next card goes up

            # 5. A permission request drops the card.
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, OTHERS[2])
            await until(card_shown)
            body = {"session_id": "c1", "cwd": "/Users/me/code/api", "hook_event_name": "PermissionRequest",
                    "tool_name": "Bash", "tool_input": {"command": "git status"}}
            asked = asyncio.create_task(page.context.request.post(
                f"{srv.base}/hook/claude/permission", data=json.dumps(body), timeout=20000,
                headers={"X-Beaver-Token": SECRET, "Content-Type": "application/json"}))
            first = await dev.hears("Task not started. Say it again after this.", start=mark, timeout=20)
            check("Priority", "a permission request drops the card first", first is not None and await until(card_hidden))
            await asked  # nobody answers it: it falls back to the Mac after 4 s

            # 6. A fix: a lab worktree, then the commit card, then a hold commits on the branch.
            before_tree = tree_print()
            fake(answer="I changed the footer date. Run the footer test to check it.", write="footer_fix.txt")
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, FIX)
            await dev.hears(readback(await parse_task(FIX, TARGETS, "scratch")), start=mark, timeout=20)
            await until(armed)
            await hold_bar(page, 1.7)
            fix_id = task_number(await dev.hears("Started. Task ", start=mark, prefix=True))
            commit_line = f"Claude changed 1 file in scratch. Commit them on branch beaver/{fix_id}? Hold for yes."
            asked = await dev.hears(commit_line, start=mark, timeout=20)
            check("Fix", "a fix ends in the commit card, read out", asked is not None, f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Fix", "the commit card's bar says 'Hold for yes'",
                  await until(card_shown) and (await page.inner_text("#lab-hold")) == "Hold for yes")
            await dev.shot("tasks-3-commit-card")
            await until(armed)
            await hold_bar(page, 1.7)
            committed = await dev.hears(f"Committed on branch beaver/{fix_id}. Nothing was pushed.", start=mark, timeout=20)
            branch = (tasks._store.get(fix_id).worktree or {}).get("branch", "")
            check("Fix", "a hold makes the lab commit on its branch", committed is not None and branch.startswith(
                f"beaver/{fix_id}-") and git("log", "-1", "--format=%s", branch).startswith(f"beaver task {fix_id}:"),
                  f"{branch} {[s['text'] for s in dev.speaks[mark:]]}")
            check("Fix", "the user's tree is unchanged and nothing was pushed",
                  tree_print() == before_tree and git("remote") == "")

            # 7. An easy question from a run the lab started: a yes card, and a hold resumes it with "Yes.".
            fake(answer="I found the cause.\n\nShould I run the tests again?")
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, ASK)
            await dev.hears(line, start=mark, timeout=20)
            await until(armed)
            await hold_bar(page, 1.7)
            easy_id = task_number(await dev.hears("Started. Task ", start=mark, prefix=True))
            question = await dev.hears("Claude on scratch asks: Should I run the tests again? Hold for yes.", start=mark,
                                       timeout=20)
            check("Easy yes", "an easy question is read word for word on a yes card",
                  question is not None and await until(card_shown), f"{[s['text'] for s in dev.speaks[mark:]]}")
            await dev.shot("tasks-4-yes-card")
            fake(answer="The tests pass now.")
            first_run = runs()[-1]
            await until(armed)
            await hold_bar(page, 1.7)
            sent_yes = await dev.hears(f"Sent yes to task {easy_id}.", start=mark, timeout=20)
            await until(lambda: "--resume" in runs()[-1]["argv"])
            resumed = runs()[-1]["argv"]
            session = first_run["argv"][first_run["argv"].index("--session-id") + 1]
            check("Easy yes", "a hold resumes the same session with 'Yes.'", sent_yes is not None and "--resume" in resumed
                  and resumed[resumed.index("--resume") + 1] == session and resumed[-1] == "Yes.", str(resumed))
            answered = await dev.hears(f"Claude finished task {easy_id} on scratch: The tests pass now. Details on your Mac.",
                                       start=mark, timeout=20)
            check("Easy yes", "and the resumed run's answer is spoken", answered is not None,
                  f"{[s['text'] for s in dev.speaks[mark:]]}")

            # 8. A question on the deny list: no bar, "Open it on your Mac."
            fake(answer="All done.\n\nShould I push the branch?")
            mark = len(dev.speaks)
            await dev.hold_and_say(ears, ASK)
            await dev.hears(line, start=mark, timeout=20)
            await until(armed)
            await hold_bar(page, 1.7)
            denied = await dev.hears("Claude on scratch asks: Should I push the branch? Open it on your Mac.", start=mark,
                                     timeout=20)
            logged = json.loads((settings.run_dir / "easy_yes.jsonl").read_text().splitlines()[-1])
            check("Easy yes", "a deny-listed question shows no bar and says 'Open it on your Mac.'",
                  denied is not None and await page.locator("#lab-card").is_hidden() and tasks.card is None,
                  f"{[s['text'] for s in dev.speaks[mark:]]}")
            check("Easy yes", "the easy-yes log says why", logged["easy"] is False and logged["reason"] == 'mentions "push"',
                  str(logged))
            check("setup", "no errors in the device page", not dev.errors, str(dev.errors[:3]))
            await watch.close()
            await ctx.close()
        await browser.close()

    shutil.rmtree(TMP, ignore_errors=True)
    failed = [r for r in results if not r[2]]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed. Screens: {SHOTS}/tasks-*.png")
    for idea, name, _, detail in failed:
        print(f"  FAIL [{idea}] {name}: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
