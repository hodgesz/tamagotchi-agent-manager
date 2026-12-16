"""The task manager: cards, holds, runs and how they end, with fake runs, a movable clock and throwaway git repos.
No real claude, codex or Devin is ever started; the one app test runs the fake claude from tests/fakes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from commands import Commands
from devin import SessionInfo
from stt import PROMPT, clean_transcript
from targets import Target
from task_manager import SHOW_SECONDS, SNOOZE_SECONDS, VALID_SECONDS, Pinned, TaskManager, TaskSettings
from task_parser import Proposal, is_task_start
from task_runners import BUSY, SAFETY, STEP_LIMIT, STOPPED, ClaudeRun, claude_resume_argv, codex_resume_argv, timed_out
from watch import Watcher
from watch_serve import create_watch_app
from watch_sources import ClaudeHooks, CodexSessions

LAB = Path(__file__).resolve().parents[2]
SECRET = "test-secret-0123456789"
LINE = "New task: Claude, investigate scratch, why the footer test fails on Mondays"
READBACK = "Claude in scratch. Investigate, read only: why the footer test fails on Mondays. Hold to start."


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def tree_print(repo):
    """git status and a hash of every file outside .git: the user's tree, to compare before and after."""
    files = sorted(p for p in Path(repo).rglob("*") if p.is_file() and ".git" not in p.parts)
    hashes = {str(p.relative_to(repo)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    return git(repo, "status", "--porcelain"), hashes, git(repo, "branch", "--show-current")


@pytest.fixture
def repo(tmp_path):
    """The user's repo: one commit, then an unfinished edit of their own."""
    folder = tmp_path / "scratch"
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    git(folder, "config", "user.name", "Test User")
    git(folder, "config", "user.email", "test@example.com")
    (folder / "footer.py").write_text("print('footer')\n")
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "first")
    (folder / "footer.py").write_text("print('my own work in progress')\n")
    return folder


def pinned(tmp_path, name):
    exe = tmp_path / "bin" / name
    exe.parent.mkdir(exist_ok=True)
    exe.write_text("#!/bin/sh\nsleep 600\n")
    exe.chmod(0o755)
    return Pinned.at(exe, "1.0 (fake)")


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


class FakeRun:
    """Stands in for ClaudeRun and CodexRun: the test plays the CLI through the callbacks."""

    def __init__(self, cls, exe, cwd, mode, args, *, on_session, on_step, on_done):
        self.agent = "claude" if cls is ClaudeRun else "codex"
        self.exe, self.cwd, self.mode, self.args = exe, Path(cwd), mode, args
        self.on_session, self.on_step, self.on_done = on_session, on_step, on_done
        self.rate_limits: dict = {}
        self.started = self.stopped = False
        self.pid = None

    async def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True
        await self.on_done(False, "", STOPPED)


class ScriptedDevin:
    def __init__(self):
        self.created: list[dict] = []
        self.sent: list[tuple[str, str]] = []
        self.status = "working"
        self.message: dict | None = None

    async def create_session(self, prompt, title=None, tags=None, max_acu_limit=None):
        sid = f"devin-s{len(self.created) + 1}"
        self.created.append({"prompt": prompt, "title": title, "tags": tags, "max_acu_limit": max_acu_limit})
        return SessionInfo(session_id=sid, devin_id=sid, url=f"https://app.devin.ai/sessions/{sid}", title=title or "",
                           status="running", status_detail="working", tags=tags or [], pull_requests=[], created_at=0,
                           updated_at=0)

    async def list_sessions(self, first=100):
        return [SessionInfo(session_id=f"devin-s{n + 1}", devin_id="", url="", title="", status="running",
                            status_detail=self.status, tags=[], pull_requests=[], created_at=0, updated_at=0)
                for n in range(len(self.created))]

    async def latest_devin_message(self, sid):
        return self.message

    async def send_message(self, sid, text):
        self.sent.append((sid, text))


class Rig:
    def __init__(self, tmp_path, repo, *, easy_yes=False, devin=None, allow_devin=False, devin_answers=False):
        self.now = 1_800_000_000.0
        self.said: list[str] = []
        self.speak_id = 0
        self.runs: list[FakeRun] = []
        self.held = self.ordering = False
        self.claude_view: dict | None = None
        self.codex_view: list | None = None
        self.watcher = Watcher(self._state, self._say, clock=lambda: self.now)
        targets = [Target("scratch", repo, "", ("scratch",), True, "me/scratch", False),
                   Target("lab", repo, "", ("the lab",), False, None, False)]
        self.settings = TaskSettings(tmp_path / "run", targets, "scratch", claude=pinned(tmp_path, "claude"),
                                     codex=pinned(tmp_path, "codex"), model=FakeModel() if easy_yes else None,
                                     easy_yes=easy_yes, allow_devin=allow_devin, devin_answers=devin_answers,
                                     worktree_root=tmp_path / "worktrees")
        self.tasks = self.manager(devin)

    def manager(self, devin=None) -> TaskManager:
        return TaskManager(self.settings, self.watcher, devin=devin, held=lambda: self.held,
                           ordering=lambda: self.ordering, claude_usage=lambda: self.claude_view,
                           codex_usage=lambda: self.codex_view, clock=lambda: self.now, make_run=self._run)

    async def _state(self, snapshot):
        pass

    async def _say(self, text, alert):
        self.speak_id += 1
        self.said.append(text)
        return self.speak_id

    def _run(self, *args, **kwargs):
        run = FakeRun(*args, **kwargs)
        self.runs.append(run)
        return run

    async def hold(self):
        """A 1.5 s hold on a beaver that played the readback."""
        card = self.tasks.card
        await self.tasks.from_device("confirm_hold", {"type": "confirm_hold", "id": card.id}, lambda i: i == card.speak_id)

    def row(self, task_id, agent="claude"):
        return next((s for s in self.watcher.snapshot()["sessions"] if s["id"] == f"{agent}:task-{task_id}"), None)


def run(scenario):
    asyncio.run(asyncio.wait_for(scenario(), 20))


def proposal(rig, agent="claude", mode="investigate", alias="scratch", task="why the footer test fails on Mondays"):
    target = next(t for t in rig.settings.targets if t.alias == alias)
    return Proposal(agent, mode, target, task, "footer test fails on Mondays", f"New task: {task}")


# The card


def test_a_task_line_puts_up_one_card_and_only_a_hold_after_the_readback_starts_it(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        await rig.tasks.heard(LINE)
        card = rig.tasks.card
        assert card.kind == "start" and rig.said[-1] == READBACK and card.speak_id == rig.speak_id
        frame = rig.tasks.card_frame()
        assert frame["type"] == "card" and frame["bar"] == "Hold to start" and frame["cancel"] == "Cancel"
        assert frame["speak_id"] == card.speak_id and frame["text"] == LINE and frame["title"] == card.title
        assert rig.tasks.card_view()["expires"] == rig.now + SHOW_SECONDS
        await rig.tasks.heard("New task: Codex, investigate scratch, which tests are slow today")
        assert rig.said[-1] == "Another card is up. Tap Cancel first. Nothing started."
        # A beaver that did not play the readback, and a stale id: neither starts anything.
        await rig.tasks.from_device("confirm_hold", {"id": card.id}, lambda i: False)
        assert rig.said[-1] == "Wait for the beaver to finish reading. Nothing started." and not rig.runs
        await rig.tasks.from_device("confirm_hold", {"id": "start-0-0"}, lambda i: True)
        assert rig.said[-1] == "That card is gone. Nothing started." and rig.tasks.card is card and not rig.runs
        await rig.hold()
        assert rig.tasks.card is None and rig.tasks.card_frame() == {"type": "card", "id": None}
        assert rig.said[-1] == "Started. Task 1."
        (started,) = rig.runs
        task = rig.tasks._store.get(1)
        assert started.started and started.agent == "claude" and started.cwd == repo
        assert started.args[started.args.index("--session-id") + 1] == task.session_id
        assert started.args[-1].endswith(LINE)  # the agent gets the whole line heard
        assert rig.row(1)["state"] == "working" and rig.row(1)["repo"] == "scratch"
        await started.on_session(task.session_id)
        await started.on_step("reading builder.py")
        assert task.state == "running" and rig.row(1)["detail"] == "reading builder.py"
        assert rig.tasks.summary() == "Tasks: task 1 is reading builder.py."
        await rig.watcher.set_focus(True)  # the user asked for this work: its end is said even in focus mode
        await started.on_done(True, "## The footer test reads local time.\n\nMore detail on the Mac.", "")
        assert rig.said[-1] == "Claude finished task 1 on scratch: The footer test reads local time. Details on your Mac."
        assert task.state == "finished" and rig.row(1)["state"] == "finished"
        assert (tmp_path / "run" / "tasks" / "1" / "result.md").read_text().startswith("## The footer")
        await rig.tasks.read_result()
        assert rig.said[-1] == rig.said[-2]
        assert rig.tasks.summary() == "1 task finished today."

    run(scenario)


def test_a_card_closes_at_30_seconds_and_no_hold_counts_after_60(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        await rig.tasks.heard(LINE)
        rig.now += SHOW_SECONDS - 1
        await rig.tasks.tick()
        assert rig.tasks.card is not None
        rig.now += 2
        await rig.tasks.tick()
        assert rig.said[-1] == "Expired. Nothing started." and rig.tasks.card is None
        assert rig.tasks._store.get(1).state == "expired" and not rig.runs
        await rig.tasks.heard(LINE)
        rig.now += VALID_SECONDS + 1  # the screen never closed it (no tick): the hold is still too late
        await rig.hold()
        assert rig.said[-1] == "Expired. Nothing started." and not rig.runs

    run(scenario)


def test_cancel_drops_the_card_and_a_permission_request_or_food_order_comes_first(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        await rig.tasks.heard(LINE)
        await rig.tasks.from_device("cancel", {"type": "cancel", "id": rig.tasks.card.id}, lambda i: True)
        assert rig.said[-1] == "Dropped." and rig.tasks._store.get(1).state == "stopped"
        await rig.tasks.heard(LINE)
        await rig.tasks.permission_arrived()
        assert rig.said[-1] == "Task not started. Say it again after this." and rig.tasks.card is None
        rig.held = True
        await rig.tasks.heard(LINE)
        assert rig.said[-1] == "Answer the permission request first. Nothing started."
        rig.held, rig.ordering = False, True
        await rig.tasks.heard(LINE)
        assert rig.said[-1] == "The beaver is busy with a food order. Nothing started." and not rig.runs

    run(scenario)


def test_a_typed_or_spoken_yes_never_accepts_a_card(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        commands = Commands(rig.watcher, tasks=rig.tasks)
        assert await commands.handle(LINE) == "task" and rig.tasks.card is not None
        assert await commands.handle("yes") == "none" and rig.said[-1] == "Hold the bar to start."
        await commands.handle("yes", {"held_at_press": None, "heard": True, "ms": 900})
        assert rig.said[-1] == "Hold the bar to start." and not rig.runs and rig.tasks.card is not None
        # Task lines never go to the food router; with tasks off they keep today's routing.
        assert commands.is_command("Codex, investigate the burger menu on mobile") and commands.is_command("stop task 3")
        assert not Commands(rig.watcher).is_command("Codex, investigate the burger menu on mobile")
        assert await commands.handle("stop task seven") == "stop" and rig.said[-1] == "Task 7 is not running."
        assert await commands.handle("what are my tasks") == "brief" and rig.said[-1].endswith("No tasks today.")

    run(scenario)


def test_guards_refuse_when_the_card_is_built_and_again_at_the_hold(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        await rig.tasks.propose(proposal(rig, mode="fix", alias="lab"))
        assert rig.said[-1] == "Lab is read only from the beaver. Nothing started."
        rig.claude_view = {"window": "five hour", "used": 96, "week": 40, "stale": False}
        await rig.tasks.propose(proposal(rig))
        assert rig.said[-1] == "Claude's five-hour limit is at 96 percent. Nothing started."
        rig.claude_view = {"window": "five hour", "used": 20, "week": 91, "stale": False}
        await rig.tasks.propose(proposal(rig))
        assert rig.said[-1] == "Claude's weekly limit is at 91 percent. Nothing started."
        rig.claude_view = {"window": "five hour", "used": 82, "week": 40, "stale": False}
        await rig.tasks.propose(proposal(rig))
        assert rig.said[-1] == ("Claude in scratch. Investigate, read only: why the footer test fails on Mondays. "
                                "Claude is at 82 percent of its five-hour limit. Hold to start.")
        rig.claude_view["used"] = 95  # the limit moved while the card was up
        await rig.hold()
        assert rig.said[-1] == "Claude's five-hour limit is at 95 percent. Nothing started." and not rig.runs
        rig.codex_view = [{"label": "5h", "used": 10.0}, {"label": "wk", "used": 92.4}]
        await rig.tasks.propose(proposal(rig, agent="codex"))
        assert rig.said[-1] == "Codex's weekly limit is at 92 percent. Nothing started."
        rig.claude_view = None
        await rig.tasks.propose(proposal(rig))
        await rig.hold()
        await rig.runs[0].on_session(rig.tasks._store.get(rig.tasks._store.all()[-1].id).session_id)
        await rig.tasks.propose(proposal(rig))
        assert rig.said[-1].startswith("Claude Code is busy with task ") and rig.said[-1].endswith("Nothing started.")
        rig.runs[0].rate_limits = {"five_hour": 0.97, "seven_day": 0.5}  # the run's own reading counts too
        await rig.runs[0].on_done(True, "Done.", "")
        await rig.tasks.propose(proposal(rig))
        assert rig.said[-1] == "Claude's five-hour limit is at 97 percent. Nothing started."
        rig.now += 16 * 60
        rig.settings.claude.path.write_text("#!/bin/sh\necho new version\n")  # the CLI was updated under the lab
        await rig.tasks.propose(proposal(rig))
        assert rig.said[-1] == "Claude changed since the lab started. Restart the lab. Nothing started."

    run(scenario)


# The New task screen: the agent is chosen on the beaver before speaking


def test_the_new_task_screen_lists_only_the_agents_that_can_start(tmp_path, repo):
    rig = Rig(tmp_path, repo)
    assert rig.tasks.available() == ["claude", "codex"]  # no Devin client
    rig.settings.codex = None
    assert rig.tasks.available() == ["claude"]
    devin = Rig(tmp_path, repo, devin=ScriptedDevin(), allow_devin=True)
    assert devin.tasks.available() == ["claude", "codex", "devin"]
    devin.settings.allow_devin = False  # ALLOW_DISPATCH off: Devin spends ACUs, so it is not offered
    assert devin.tasks.available() == ["claude", "codex"]


def test_words_for_a_chosen_agent_become_its_card_with_the_readback_as_the_question(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo, devin=ScriptedDevin(), allow_devin=True)
        await rig.tasks.heard("Investigate why the footer test fails on Mondays", "devin")
        card = rig.tasks.card
        assert rig.said[-1] == ("Devin in scratch, up to 2 ACUs, asked not to push: Investigate why the footer test "
                                "fails on Mondays. Hold to start.")
        frame = rig.tasks.card_frame()
        assert (frame["agent"], frame["alias"], frame["kind"]) == ("Devin", "scratch", "start")
        assert frame["question"] == ("Devin in scratch, up to 2 ACUs, asked not to push: Investigate why the footer "
                                     "test fails on Mondays.")
        assert rig.tasks._store.get(card.task_id).agent == "devin"
        await rig.tasks.cancel()
        await rig.tasks.heard("fix the footer date on Mondays please", "devin")
        assert rig.said[-1] == "Devin only investigates and reports from the beaver. Nothing started."
        assert rig.tasks.card is None
        # An agent that cannot start says why, before anything is read.
        alone = Rig(tmp_path, repo)
        await alone.tasks.heard("Investigate why the footer test fails on Mondays", "devin")
        assert alone.said[-1] == "Devin is not connected. Nothing started." and alone.tasks.card is None

    run(scenario)


def test_redo_replaces_the_card_for_the_same_agent_and_a_refused_redo_keeps_it(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        await rig.tasks.heard("Investigate why the footer test fails on Mondays", "codex")
        first = rig.tasks.card
        await rig.tasks.redo(first.id, "Claude, report, why the footer test fails on Sundays")
        second = rig.tasks.card
        assert second is not first and second.kind == "start"
        old, new = rig.tasks._store.get(first.task_id), rig.tasks._store.get(second.task_id)
        assert old.state == "stopped" and old.failure == "Replaced."
        assert (new.agent, new.mode, new.task) == ("codex", "report", "why the footer test fails on Sundays")
        assert rig.said[-1] == "Codex in scratch. Report, read only: why the footer test fails on Sundays. Hold to start."
        assert rig.tasks.card_frame()["question"] == ("Codex in scratch. Report, read only: why the footer test fails "
                                                      "on Sundays.")
        await rig.tasks.redo(second.id, "the footer")  # too short: the card stays as it was
        assert rig.said[-1] == "The task needs at least four words. Nothing started." and rig.tasks.card is second
        await rig.tasks.redo(first.id, "Investigate why the header test fails on Mondays")  # a card already replaced
        assert rig.said[-1] == "That card is gone. Nothing started." and rig.tasks.card is second
        await rig.hold()
        assert rig.said[-1] == "Started. Task 2." and rig.runs[0].agent == "codex" and not rig.tasks.card
        await rig.tasks.redo(second.id, "Investigate why the header test fails on Mondays")  # no card up
        assert rig.said[-1] == "That card is gone. Nothing started." and len(rig.runs) == 1

    run(scenario)


# Fixes


def test_a_fix_runs_in_a_lab_worktree_and_a_hold_commits_on_its_branch(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        before = tree_print(repo)
        await rig.tasks.propose(proposal(rig, mode="fix", task="the footer date on Mondays"))
        assert rig.said[-1] == ("Claude in scratch. Fix, on a new branch from your last commit. Your files stay as "
                                "they are: the footer date on Mondays. Hold to start.")
        await rig.hold()
        (fix,) = rig.runs
        task = rig.tasks._store.get(1)
        assert (tmp_path / "worktrees").resolve() in fix.cwd.resolve().parents and task.worktree["branch"].startswith(
            "beaver/1-")
        assert "acceptEdits" in fix.args and (fix.cwd / "footer.py").read_text() == "print('footer')\n"  # last commit
        (fix.cwd / "footer.py").write_text("print('footer, fixed')\n")
        await fix.on_session(task.session_id)
        await fix.on_done(True, "Changed the footer date. Run the footer test.", "")
        assert rig.said[-1] == "Claude changed 1 file in scratch. Commit them on branch beaver/1? Hold for yes."
        assert rig.tasks.card.kind == "commit" and rig.tasks.card_frame()["bar"] == "Hold for yes"
        assert task.state == "waiting" and "1 file changed" in task.worktree["stat"]
        await rig.hold()
        assert rig.said[-1] == "Committed on branch beaver/1. Nothing was pushed." and task.state == "finished"
        branch = task.worktree["branch"]
        assert git(repo, "log", "-1", "--format=%s", branch) == "beaver task 1: the footer date on Mondays"
        assert git(repo, "remote") == "" and tree_print(repo) == before  # nothing pushed, the user's tree untouched
        logged = [json.loads(line) for line in (tmp_path / "run" / "easy_yes.jsonl").read_text().splitlines()]
        assert logged[-1]["sent"] == "commit" and logged[-1]["held"] is True and logged[-1]["head"] == task.worktree["base"]
        # A fix that changed nothing leaves no worktree and no branch behind.
        await rig.tasks.propose(proposal(rig, mode="fix", task="the footer color on Fridays"))
        await rig.hold()
        empty = rig.runs[-1]
        await empty.on_done(True, "Nothing needed changing.", "")
        assert rig.said[-1] == "Claude changed no files in scratch. Nothing needed changing. Details on your Mac."
        assert not empty.cwd.exists() and "beaver/2-" not in git(repo, "branch", "--list", "beaver/*")
        assert tree_print(repo) == before

    run(scenario)


# Easy yes


def test_an_easy_question_gets_a_yes_card_and_a_hold_resumes_the_same_session(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo, easy_yes=True)
        commands = Commands(rig.watcher, tasks=rig.tasks)
        await rig.tasks.propose(proposal(rig))
        await rig.hold()
        first = rig.runs[0]
        task = rig.tasks._store.get(1)
        await first.on_session(task.session_id)
        await first.on_done(True, "I found the cause.\n\nShould I run the tests again?", "")
        assert rig.said[-1] == "Claude on scratch asks: Should I run the tests again? Hold for yes."
        assert rig.tasks.card.kind == "yes" and rig.row(1)["state"] == "waiting"
        await commands.handle("yes")
        assert rig.said[-1] == "Hold the bar for yes." and len(rig.runs) == 1
        await rig.tasks.cancel()  # Not now: back in 10 minutes
        assert rig.said[-1] == "Not now. I'll ask again in 10 minutes." and rig.tasks.card is None
        rig.now += SNOOZE_SECONDS - 5
        await rig.tasks.tick()
        assert rig.tasks.card is None
        rig.now += 10
        await rig.tasks.tick()
        assert rig.said[-1] == "Claude on scratch asks: Should I run the tests again? Hold for yes."
        await rig.hold()
        resumed = rig.runs[1]
        assert resumed.args == claude_resume_argv(task.session_id, "Yes.", "investigate") and resumed.cwd == repo
        assert rig.said[-1] == "Sent yes to task 1." and task.state == "running"
        logged = [json.loads(line) for line in (tmp_path / "run" / "easy_yes.jsonl").read_text().splitlines()]
        assert [(x["held"], x["sent"]) for x in logged] == [(False, ""), (True, "Yes.")]
        assert logged[-1]["head"] == git(repo, "rev-parse", "HEAD") and logged[-1]["category"] == "run_tests"
        # A question on the deny list gets no card, whatever the model says.
        await resumed.on_done(True, "Tests pass.\n\nShould I push the branch?", "")
        assert rig.said[-1] == "Claude on scratch asks: Should I push the branch? Open it on your Mac."
        assert rig.tasks.card is None and task.state == "waiting"
        logged = json.loads((tmp_path / "run" / "easy_yes.jsonl").read_text().splitlines()[-1])
        assert logged["easy"] is False and logged["reason"] == 'mentions "push"' and logged["shown"] is False

    run(scenario)


def test_a_yes_card_is_void_once_its_question_changes_and_a_busy_codex_thread_keeps_waiting(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo, easy_yes=True)
        await rig.tasks.propose(proposal(rig, agent="codex"))
        await rig.hold()
        first = rig.runs[0]
        await first.on_session("thread-1")
        assert rig.tasks.owns_thread("thread-1")
        await first.on_done(True, "Found it.\n\nShould I run the tests again?", "")
        task = rig.tasks._store.get(1)
        task.question = "Should I run the linter?"  # the agent moved on: the card on screen is about another question
        await rig.hold()
        assert rig.said[-1] == "That question changed. Nothing was sent." and len(rig.runs) == 1
        await rig.tasks.stop(1)
        assert rig.said[-1] == "Task 1 was stopped. Nothing changed in your files." and task.state == "stopped"
        await rig.tasks.propose(proposal(rig, agent="codex"))
        await rig.hold()
        second = rig.runs[1]
        await second.on_session("thread-2")
        await second.on_done(True, "Found it.\n\nShould I run the tests again?", "")
        await rig.hold()
        resumed = rig.runs[2]
        assert resumed.args == codex_resume_argv("thread-2", "Yes.", "investigate",
                                                 tmp_path / "run" / "tasks" / "2" / "last-yes.txt", "gpt-6.1-terra")
        await resumed.on_done(False, "", BUSY)
        assert rig.said[-1] == "Codex is busy with that thread somewhere else. Nothing was sent."
        again = rig.tasks._store.get(2)
        assert again.state == "waiting" and again.question == "Should I run the tests again?"

    run(scenario)


# Ends, stops, Devin and restarts


@pytest.mark.parametrize("failure, line", [
    (SAFETY, "Task 1 failed a safety check and did not run."),
    (STEP_LIMIT, "Task 1 hit its step limit. Nothing changed in your files."),
    (timed_out(900), "Task 1 ran over 15 minutes and was stopped. Nothing changed in your files."),
])
def test_a_failure_says_what_did_not_happen(tmp_path, repo, failure, line):
    async def scenario():
        rig = Rig(tmp_path, repo)
        await rig.watcher.set_focus(True)
        await rig.tasks.propose(proposal(rig))
        await rig.hold()
        await rig.runs[0].on_done(False, "", failure)
        assert rig.said[-1] == line and rig.tasks._store.get(1).state == "failed" and rig.row(1)["state"] == "error"

    run(scenario)


def test_stop_task_stops_the_one_running_and_names_two(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        for agent in ("claude", "codex"):
            await rig.tasks.propose(proposal(rig, agent=agent))
            await rig.hold()
        await rig.tasks.stop()
        assert rig.said[-1] == "Tasks 1 and 2 are running. Say stop task and its number. Nothing was stopped."
        assert not any(r.stopped for r in rig.runs)
        await rig.tasks.stop(2)
        assert rig.runs[1].stopped and rig.said[-1] == "Task 2 was stopped. Nothing changed in your files."
        assert rig.tasks._store.get(2).state == "stopped"
        await rig.tasks.stop()
        assert rig.runs[0].stopped and rig.tasks._store.get(1).state == "stopped"
        await rig.tasks.stop()
        assert rig.said[-1] == "No task is running."

    run(scenario)


@pytest.mark.parametrize("prefix", ["new task", "start a session", "dispatch"])
def test_legacy_dispatch_waits_for_the_devin_task_card_and_hold(tmp_path, repo, prefix):
    async def scenario():
        devin = ScriptedDevin()
        rig = Rig(tmp_path, repo, devin=devin, allow_devin=True)
        commands = Commands(rig.watcher, devin, allow_dispatch=True, tasks=rig.tasks)
        assert await commands.handle(f"{prefix}: Devin, investigate scratch, why the footer test fails") == "task"
        assert rig.tasks.card.kind == "start" and not devin.created
        await rig.hold()
        created, = devin.created
        assert created["max_acu_limit"] == 2

    run(scenario)


def test_devin_tasks_are_titled_tagged_capped_and_take_an_easy_yes(tmp_path, repo):
    async def scenario():
        devin = ScriptedDevin()
        rig = Rig(tmp_path, repo, easy_yes=True, devin=devin, allow_devin=True, devin_answers=True)
        await rig.tasks.propose(proposal(rig, agent="devin"))
        assert rig.said[-1] == ("Devin in scratch, up to 2 ACUs, asked not to push: why the footer test fails on "
                                "Mondays. Hold to start.")
        await rig.hold()
        (created,) = devin.created
        assert created["title"] == "beaver 1: footer test fails on Mondays" and created["max_acu_limit"] == 2
        assert created["tags"] == ["beaver", "beaver-task-1", "investigate"]
        assert created["prompt"].startswith("Repository: me/scratch\n\nDo not create branches")
        assert rig.said[-1] == "Started. Task 1." and rig.tasks.owns_devin("devin-s1") and not rig.runs
        await rig.tasks.tick()
        assert rig.row(1, "devin")["detail"] == "working"
        devin.status = "waiting_for_user"
        devin.message = {"event_id": "e1", "message": "The cause is a time zone.\n\nShould I run the tests again?"}
        await rig.tasks.tick()
        assert rig.said[-1] == "Devin on scratch asks: Should I run the tests again? Hold for yes."
        await rig.hold()
        assert devin.sent == [("devin-s1", "Yes.")] and rig.said[-1] == "Sent yes to task 1."
        await rig.tasks.tick()
        assert rig.tasks.card is None  # the same message is never asked twice
        devin.status, devin.message = "finished", {"event_id": "e2", "message": "Tests pass on every day."}
        await rig.tasks.tick()
        assert rig.said[-1] == "Devin finished task 1 on scratch: Tests pass on every day. Details on your Mac."
        for _ in range(2):  # two more today, then the cap
            devin.status = "working"
            await rig.tasks.propose(proposal(rig, agent="devin"))
            await rig.hold()
            devin.status = "finished"
            await rig.tasks.tick()
        await rig.tasks.propose(proposal(rig, agent="devin"))
        assert rig.said[-1] == "Devin already ran 3 tasks today. Nothing started." and len(devin.created) == 3
        rig.settings.allow_devin = False
        rig.now += 86400
        await rig.tasks.propose(proposal(rig, agent="devin"))
        assert rig.said[-1] == "Starting Devin from the beaver is turned off. Nothing started."
        await rig.tasks.propose(proposal(rig, agent="devin", mode="fix"))
        assert rig.said[-1] == "Starting Devin from the beaver is turned off. Nothing started."

    run(scenario)


def test_a_restart_marks_open_tasks_interrupted_and_ends_their_leftover_process_group(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        await rig.tasks.propose(proposal(rig))
        await rig.hold()
        exe = rig.settings.claude.path
        left = subprocess.Popen([str(exe)], start_new_session=True)  # what the dead lab's run would still be
        (tmp_path / "run" / "tasks" / "1" / "pid").write_text(f"{left.pid} {exe}")
        await rig.tasks.propose(proposal(rig, agent="codex"))  # a card that was up when the lab went down
        again = rig.manager()
        assert [t.id for t in again.interrupted] == [1]
        assert again._store.get(1).state == "interrupted" and again._store.get(2).state == "expired"
        assert left.wait(timeout=5) == -9 and not (tmp_path / "run" / "tasks" / "1" / "pid").exists()

    run(scenario)


def test_codex_threads_a_task_owns_get_no_second_row(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        rig.now = time.time()  # Codex files count while written in the last half hour
        day = time.localtime(rig.now)
        folder = tmp_path / "sessions" / f"{day.tm_year:04d}" / f"{day.tm_mon:02d}" / f"{day.tm_mday:02d}"
        folder.mkdir(parents=True)
        codex = CodexSessions(rig.watcher, tmp_path / "sessions", None, clock=lambda: rig.now,
                              owned=rig.tasks.owns_thread)
        lines = [{"type": "session_meta", "payload": {"id": "thread-9", "cwd": str(repo)}},
                 {"type": "event_msg", "payload": {"type": "task_started"}}]
        (folder / "rollout-thread-9.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
        await codex.poll()
        assert rig.watcher.state_of("codex", "thread-9") == "working"  # nobody owns it yet: a row of its own
        await rig.tasks.propose(proposal(rig, agent="codex"))
        await rig.hold()
        await rig.runs[0].on_session("thread-9")
        with open(folder / "rollout-thread-9.jsonl", "a") as f:
            f.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "5"}}))
            f.write("\n")
        await codex.poll()
        assert rig.watcher.state_of("codex", "thread-9") is None and rig.row(1, "codex")["state"] == "working"

    run(scenario)


def test_claude_transcripts_a_task_owns_get_no_second_row(tmp_path, repo):
    async def scenario():
        rig = Rig(tmp_path, repo)
        await rig.tasks.propose(proposal(rig))
        await rig.hold()
        task = rig.tasks._store.get(1)
        assert task.session_id and rig.tasks.owns_claude(task.session_id)
        root = tmp_path / "projects"
        folder = root / "worktree"
        folder.mkdir(parents=True)
        owned = folder / f"{task.session_id}.jsonl"
        record = {"type": "user", "cwd": str(repo), "message": {"content": "Synthetic prompt"}}
        for path in (owned, folder / "unowned.jsonl"):
            path.write_text(json.dumps(record) + "\n")
        rig.now = owned.stat().st_mtime
        hooks = ClaudeHooks(rig.watcher, root, owned=rig.tasks.owns_claude)
        await hooks.poll()
        assert rig.row(1)["state"] == "working"
        assert rig.watcher.state_of("claude", task.session_id) is None
        assert rig.watcher.state_of("claude", "unowned") == "working"

    run(scenario)


# Speech to text and the app


def test_the_stt_prompt_names_the_task_words_and_still_drops_an_echo_but_never_a_task_line():
    assert "investigate" in PROMPT and "mail service" in PROMPT and not is_task_start(PROMPT)
    assert clean_transcript(PROMPT) == ""
    phrases = json.loads((LAB / "e2e/data/task_phrases.json").read_text())
    tasks = [p["say"] for p in phrases if p.get("agent")]
    assert tasks and [s for s in tasks if clean_transcript(s) != " ".join(s.split())] == []


def test_the_app_routes_a_beavers_hold_to_the_card_but_typing_yes_never_starts_it(tmp_path, repo):
    from test_task_runners import fake_cli
    from test_watch import WavSpeaker

    exe, fake_log = fake_cli(tmp_path, "claude", "ok")
    settings = TaskSettings(tmp_path / "run", [Target("scratch", repo, "", ("scratch",), True, None, False)], "scratch",
                            claude=Pinned.at(exe), worktree_root=tmp_path / "worktrees")
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, tasks=settings)
    tasks = app.state.tasks

    def card_frame(ws):
        while True:
            msg = ws.receive_json()
            if msg.get("type") == "card" and msg.get("speak_id"):
                return msg

    with TestClient(app) as local:
        with local.websocket_connect(f"/ws?token={SECRET}") as dev, \
                local.websocket_connect(f"/watch/ws?token={SECRET}") as page:
            dev.receive_json(), page.receive_json()
            page.send_json({"type": "say", "text": LINE})  # typed on a page: it may propose, never accept
            card = card_frame(dev)
            page.send_json({"type": "say", "text": "yes"})
            dev.send_json({"type": "confirm_hold", "id": card["id"]})  # before this beaver played the readback
            time.sleep(0.5)
            assert tasks.card is not None and not fake_log.exists()
            dev.send_json({"type": "speak_done", "id": card["speak_id"]})
            dev.send_json({"type": "confirm_hold", "id": card["id"]})
            deadline = time.monotonic() + 10
            while tasks._store.get(1).state != "finished" and time.monotonic() < deadline:
                time.sleep(0.1)
            assert tasks._store.get(1).state == "finished" and tasks._store.get(1).result == "pong"
            started = json.loads(fake_log.read_text().splitlines()[0])
            assert "--session-id" in started["argv"] and started["argv"][-1].endswith(LINE)


def test_a_lab_beaver_gets_the_agents_on_its_board_and_a_hold_on_one_puts_up_the_new_task_card(tmp_path, repo):
    from device_link import TASK_CHOICE
    from test_watch import WavSpeaker

    async def ears(pcm):
        return "Investigate why the footer test fails on Mondays"

    settings = TaskSettings(tmp_path / "run", [Target("scratch", repo, "", ("scratch",), True, None, False)], "scratch",
                            claude=pinned(tmp_path, "claude"), worktree_root=tmp_path / "worktrees")
    app = create_watch_app(SECRET, usage_file=None, speaker=WavSpeaker(tmp_path), card_seconds=60, tasks=settings,
                           transcribe=ears)

    def next_of(ws, kind, test=lambda m: True):
        while True:
            frame = ws.receive()
            msg = json.loads(frame["text"]) if frame.get("text") else {}  # speech audio comes as bytes
            if msg.get("type") == kind and test(msg):
                return msg

    with TestClient(app) as client, client.websocket_connect(f"/ws?token={SECRET}") as dev:
        dev.send_json({"type": "hello", "stream": True, "board": True})
        assert next_of(dev, "board")["tasks"] == ["claude"]  # Codex was not found, Devin is not connected
        dev.send_json({"type": "task_agent", "agent": "claude"})
        dev.send_json({"type": "ptt_start", "turn": 1})
        dev.send_bytes(b"\x01\x00" * 8000)
        dev.send_json({"type": "ptt_end", "turn": 1})
        card = next_of(dev, "choice", lambda m: bool(m.get("id")))
        assert card["id"].startswith(TASK_CHOICE + "start-") and card["agent"] == "Claude Code"
        assert card["title"] == "New task - scratch" and card["options"] == ["Start", "Cancel"]
        assert card["question"] == "Claude in scratch. Investigate, read only: Investigate why the footer test fails on Mondays."
        assert card["other"] is True and card["other_label"] == "Redo"
        dev.send_json({"type": "choose", "id": card["id"], "index": 1})  # Cancel
        assert next_of(dev, "choice", lambda m: m.get("id") is None) and app.state.tasks.card is None
